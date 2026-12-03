"""Call every daemon route the desktop app uses on native Windows, in the VM, and write what each answered to action-sweep.json.

Usage (on the Mac): python3 scripts/windows/action_sweep.py [--keep]

The end-to-end demo (mvp_demo.py) walks one path through the daemon; the person keeps
finding the rest by clicking in the app (a sign-in's save, "End practice run"), each a
POSIX-only call on a route the demo never reached. This calls them all, in an order that
makes sense: the reads, the settings writes, a session whose supervisor assigns one Haiku
worker, every session, agent and workspace action on them, a practice run started and
ended, and the daemon stopped and started again. It starts the daemon as mvp_demo.py does
(its Demo class: a temp BRINDLE_HOME, a fresh git repo, a private psmux server) and reads
nothing from the person's own brindle.

Every route in src/brindle/daemon/api-schema.json is in the report: called (each call's
HTTP status, error code and message, the job's end for a 202, and for every 5xx or
"internal" the last frames of the tracebacks the daemon logged meanwhile), skipped with
the reason (an outside account, money, or the VM's shared setup that the person and other
workers use), or not called with why. The Mac side adds whether the app's client calls
the route (app/src, by its paths).

It uses the VM's Claude Code sign-in for a few short turns (a supervisor, one Haiku worker,
a reviewer, a rewound worker, a practice run's supervisor). It kills only what it started:
its own psmux servers, by name, and its own daemon.
"""
from __future__ import annotations      # the Mac's own python3 may be 3.9

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import closing
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
REPORT = HERE / "action-sweep.json"
SCHEMA = REPO / "src" / "brindle" / "daemon" / "api-schema.json"
MARK = "ACTION-SWEEP-REPORT "
sys.path.insert(0, str(HERE))
from mvp_demo import Demo, Failed, redacted, writable  # noqa: E402 - beside this file

WAIT_S = 60          # seconds a request may take (the app waits 60)
JOB_S = 120          # seconds a 202's job gets to end
WORKER_MINUTES = 15
SETTLE_MINUTES = 5       # for an agent to finish a turn before an edit or a send
LINE = "hello from the action sweep"
TASK = (f"This is a tiny test. Make exactly one assign call now, and do nothing else yourself: "
        f"agent_profile \"dev.claude-haiku\", weight \"light\", branch \"sweep/add-line\", files [\"NOTES.md\"], "
        f"task \"Append one line to NOTES.md that says exactly: {LINE}. Commit it, then report.\", "
        f"done_when \"git grep -q sweep NOTES.md passes\". Don't edit any file, don't set a goal, "
        f"and don't review or merge. Then stop.")
FAKE = "sweep-none"     # an id nothing has: the route's own refusal is what's checked

# Not called, and why. Everything else in the schema is.
SKIPPED = {
    ("POST", "/v1/account/login"): "brindle account sign-in (an outside account)",
    ("POST", "/v1/account/org-link"): "links a brindle account's organization (an outside account)",
    ("POST", "/v1/account/switch-org"): "switches a brindle account's organization (an outside account)",
    ("POST", "/v1/github/connection"): "starts GitHub's device sign-in (an outside account)",
    ("POST", "/v1/sessions/{root:path}/pr"): "pushes and opens a GitHub PR (GitHub posting)",
    ("POST", "/v1/sessions/{root:path}/pr/push"): "pushes to a session's GitHub PR (GitHub posting)",
    ("POST", "/v1/workspaces/{id:path}/pr"): "opens a GitHub PR (GitHub posting)",
    ("POST", "/v1/providers/{provider}/login"): "a provider's interactive sign-in (an outside account)",
    ("POST", "/v1/providers/{provider}/cloud-sign-in"): "a cloud provider's sign-in (an outside account)",
    ("POST", "/v1/providers/{provider}/logout"): "signs out brindle's Claude Code home (~/.config/brindle/config), "
                                                  "which the VM's other brindle runs share",
    ("POST", "/v1/providers/{provider}/sign-out"): "as logout: the shared provider home's sign-in",
    ("POST", "/v1/providers/{provider}/consent"): "accepts a provider's first-run notes, which only the account's "
                                                   "person may do",
    ("PUT", "/v1/providers/{provider}/connection"): "writes the shared provider home's connection settings",
    ("POST", "/v1/providers/{provider}/install"): "installs a provider CLI machine-wide",
    ("POST", "/v1/developer-tools/install"): "installs developer tools machine-wide",
    ("POST", "/v1/engine/upgrade"): "replaces the VM's installed brindle, which another worker uses",
    ("POST", "/v1/setup/codex-hook"): "writes the VM user's own ~/.codex hooks",
    ("POST", "/v1/active-ping/send"): "posts a usage ping to brindle's server (outside service)",
}


# -- in the VM ------------------------------------------------------------------------------------


def frames(text: str) -> list[dict]:
    """Each traceback in ``text``: its last frames (file:line in function) and its exception line."""
    found = []
    for block in text.split("Traceback (most recent call last):")[1:]:
        lines = block.splitlines()
        stack, exception = [], ""
        for i, line in enumerate(lines):
            m = re.match(r'\s+File "([^"]+)", line (\d+), in (.+)', line)
            if m:
                path = m.group(1).replace("\\", "/")
                path = path.split("/site-packages/")[-1].split("/src/")[-1]
                stack.append(f"{path}:{m.group(2)} in {m.group(3)}")
            elif stack and line and not line.startswith((" ", "\t")):
                exception = line.strip()
                break
        found.append({"frames": stack[-5:], "exception": exception[:400]})
    return found + boxed(text)


def short(path: str) -> str:
    path = path.replace("\\", "/")
    return path.split("/site-packages/")[-1].split("/src/")[-1]


def boxed(text: str) -> list[dict]:
    """The tracebacks a rich log handler drew (once the daemon has imported the MCP server, which
    installs one): in an 80-column box, each frame's "path:line in function" wrapped over lines that
    start at the box's edge, its code indented below; the exception under the box."""
    found, lines = [], text.splitlines()
    for i, line in enumerate(lines):
        if "Traceback (most recent" not in line or "┌" not in line:
            continue
        left = line.index("┌")
        stack, header, j = [], "", i + 1
        while j < len(lines) and "└" not in lines[j]:
            cell = lines[j][left + 1:].rsplit("│", 1)[0]       # after the box's left edge
            cell = cell[1:] if cell.startswith(" ") else cell   # and its one space of padding
            if cell.strip() and not cell.startswith(" "):
                header += cell.rstrip()
            elif header:
                m = re.match(r"(.+\.py):(\d+)\s*in\s*(\S+)", header)
                if m:
                    stack.append(f"{short(m.group(1))}:{m.group(2)} in {m.group(3)}")
                header = ""
            j += 1
        said = []
        for after in lines[j + 1:]:
            if not after[:left].strip() == "" or not after.strip() or "┌" in after or after.strip().startswith("The above"):
                break
            said.append(after.strip())
        found.append({"frames": stack[-5:], "exception": " ".join(said)[:400]})
    return found


class Sweep(Demo):
    def __init__(self, commit: str) -> None:
        super().__init__(commit)
        self.calls: list[dict] = []
        self.phases: list[dict] = []
        self.log = self.home / "app-daemon.log"
        self.repo2 = self.base / "repo2"
        self.worker_id = self.worker_ws = self.root_ws = None
        self.restart_note = ""

    # Calling, and writing down what came back

    def size(self) -> int:
        try:
            return self.log.stat().st_size
        except OSError:
            return 0

    def logged(self, since: int) -> str:
        try:
            with open(self.log, "rb") as f:
                f.seek(since)
                return f.read().decode("utf-8", "replace")
        except OSError:
            return ""

    def raw(self, method: str, path: str, body=None, query: dict | None = None):
        """(status, parsed body or text) of one request, whatever it answered."""
        url = f"http://127.0.0.1:{self.info['port']}{path}"
        if query:
            url += "?" + urllib.parse.urlencode({k: v for k, v in query.items() if v is not None})
        data = None if method == "GET" else json.dumps({} if body is None else body).encode()
        ask = urllib.request.Request(url, data=data, method=method,
                                     headers={"Authorization": f"Bearer {self.info['token']}",
                                              "Content-Type": "application/json", "Accept": "application/json"})
        try:
            with urllib.request.urlopen(ask, timeout=WAIT_S) as answer:
                status, text = answer.status, answer.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            status, text = e.code, e.read().decode("utf-8", "replace")
        except (urllib.error.URLError, OSError) as e:
            return 0, f"{type(e).__name__}: {e}"
        try:
            return status, json.loads(text)
        except ValueError:
            return status, text

    def hit(self, method: str, route: str, path: str | None = None, body=None, query: dict | None = None,
            job_s: float = JOB_S, note: str = ""):
        """Call ``route`` (the schema's template) at ``path`` and write it down. Answers the parsed body."""
        since, began = self.size(), time.monotonic()
        status, got = self.raw(method, path or route, body, query)
        entry = {"method": method, "route": route, "path": path or route, "status": status,
                 "ms": round((time.monotonic() - began) * 1000)}
        if note:
            entry["note"] = note
        error = got.get("error") if isinstance(got, dict) else None
        if isinstance(error, dict):
            entry["code"], entry["message"] = error.get("code"), str(error.get("message"))[:300]
        elif isinstance(error, str):
            entry["code"], entry["message"] = "error", error[:300]
        elif isinstance(got, dict) and (got.get("conflict") or got.get("preflight")):
            entry["code"] = "conflict" if got.get("conflict") else "preflight"
            entry["message"] = json.dumps(got)[:300]
        elif status == 0 or isinstance(got, str):      # JSON's null is an answer too
            entry["code"], entry["message"] = ("unreachable" if status == 0 else "not_json"), str(got)[:300]
        if status == 202 and isinstance(got, dict) and got.get("job"):
            entry["job"] = self.job_end(got["job"], job_s)
        text = self.logged(since)
        bad = status >= 500 or status == 0 or entry.get("code") == "internal" or \
            (entry.get("job") or {}).get("code") == "internal"
        if bad or "Traceback" in text:
            entry["tracebacks"] = frames(text)
        self.calls.append(entry)
        flag = "FAIL" if bad else "    "
        print(f"{flag} {status} {method} {path or route} {entry.get('code') or ''} "
              f"{(entry.get('job') or {}).get('state', '')}", flush=True)
        return got

    def job_end(self, job: str, seconds: float) -> dict:
        """How a 202's job ended, from the event the daemon published for it."""
        def look():
            rows = self.rows("SELECT kind, payload FROM events WHERE kind IN ('job.done', 'job.failed') "
                             "AND json_extract(payload, '$.job') = ?", job)
            return rows[0] if rows else None

        ends, tick = time.monotonic() + seconds, threading.Event()
        while (row := look()) is None:
            if time.monotonic() > ends:
                return {"id": job, "state": "still running"}
            tick.wait(1)
        payload = json.loads(row["payload"])
        out = {"id": job, "state": row["kind"].split(".")[1], "kind": payload.get("job_kind")}
        if isinstance(payload.get("error"), dict):
            out["code"], out["message"] = payload["error"].get("code"), str(payload["error"].get("message"))[:300]
        return out

    def ws(self, route: str, target: str, then: list[dict] | None = None, seconds: float = 8) -> None:
        """A WebSocket route: the handshake, the token, ``then``'s frames; what came back."""
        import socket

        from wsproto import ConnectionType, WSConnection
        from wsproto.events import AcceptConnection, BytesMessage, CloseConnection, RejectConnection, Request, \
            TextMessage

        since, began = self.size(), time.monotonic()
        entry = {"method": "WS", "route": route, "path": urllib.parse.unquote(target), "frames": 0}
        conn, ends = WSConnection(ConnectionType.CLIENT), time.monotonic() + seconds
        try:
            with socket.create_connection(("127.0.0.1", self.info["port"])) as sock:
                sock.settimeout(1)
                sock.sendall(conn.send(Request(host=f"127.0.0.1:{self.info['port']}", target=target)))
                while time.monotonic() < ends and "closed" not in entry:
                    try:
                        data = sock.recv(65536)
                    except OSError:
                        if entry["frames"]:
                            break
                        continue
                    conn.receive_data(data or None)
                    for event in conn.events():
                        if isinstance(event, AcceptConnection):
                            entry["status"] = 101
                            sock.sendall(conn.send(TextMessage(self.info["token"])))
                            for frame in then or []:
                                sock.sendall(conn.send(TextMessage(json.dumps(frame))))
                        elif isinstance(event, RejectConnection):
                            entry["status"], entry["closed"] = event.status_code, "rejected"
                        elif isinstance(event, (TextMessage, BytesMessage)):
                            entry["frames"] += 1
                            if isinstance(event, TextMessage) and "first" not in entry:
                                entry["first"] = redacted(event.data[:200])
                        elif isinstance(event, CloseConnection):
                            entry["closed"] = f"{event.code} {event.reason or ''}".strip()
                    if not data:
                        break
        except OSError as e:
            entry["status"], entry["code"], entry["message"] = 0, "unreachable", f"{type(e).__name__}: {e}"
        entry["ms"] = round((time.monotonic() - began) * 1000)
        text = self.logged(since)
        if "Traceback" in text:
            entry["tracebacks"] = frames(text)
        self.calls.append(entry)
        print(f"     WS {target} {entry.get('status')} frames {entry['frames']} {entry.get('closed', '')}", flush=True)

    def phase(self, name: str, run) -> None:
        try:
            run()
            self.phases.append({"name": name, "ok": True})
        except Exception as e:  # noqa: BLE001 - one phase's end is written down, and the next runs
            self.phases.append({"name": name, "ok": False, "detail": f"{type(e).__name__}: {e}"[:600]})
            print(f"PHASE {name} stopped: {type(e).__name__}: {e}", flush=True)

    def settled(self, agent_id: str, why: str) -> str:
        """Wait (up to SETTLE_MINUTES) for ``agent_id`` to finish its turn, as the app's edit and send
        buttons do: a busy agent refuses them with 409, and the route's own work never runs. Returns
        what was seen, for the next call's note."""
        def idle():
            row = self.agent(agent_id)
            return row if row and row["status"] in ("idle", "done", "failed") else None
        try:
            return f"after {agent_id} went {self.until(f'{agent_id} idle, {why}', SETTLE_MINUTES, idle)['status']}"
        except Failed:
            row = self.agent(agent_id)
            return f"{agent_id} still {row['status'] if row else 'gone'} after {SETTLE_MINUTES} minutes"

    # Setting up

    def make_repo(self) -> str:
        (self.repo / ".brindle").mkdir(parents=True)
        (self.repo / "docs").mkdir()
        (self.repo / "NOTES.md").write_text("# Notes\n", encoding="utf-8")
        (self.repo / "docs" / "guide.md").write_text("# Guide\n\nHow the notes are kept.\n", encoding="utf-8")
        (self.repo / ".brindle" / "config.json").write_text(json.dumps({
            "checks": ["git grep -q Notes -- NOTES.md"], "review": False, "review_profile": "review.claude-sonnet.low",
            "supervisor_profile": "dev.claude-haiku", "routing": {"light": ["dev.claude-haiku"]},
            "local_models": False, "fetch": False, "max_agents": 2, "auto_merge_default_branch": False,
        }, indent=2) + "\n", encoding="utf-8")
        subprocess.run(["git", "init", "-q", "-b", "main", str(self.repo)], check=True)
        self.git("config", "user.name", "brindle sweep")
        self.git("config", "user.email", "sweep@brindle.invalid")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "notes and a guide")
        self.repo2.mkdir()
        # For POST /v1/keys/{name}/import: a name with no provider check, so nothing is sent anywhere.
        self.env["AZURE_OPENAI_API_KEY"] = "sweep-not-a-key-from-the-environment"
        return f"{self.repo}; BRINDLE_HOME {self.home} is new"

    def start_daemon(self) -> str:
        self.home.mkdir(exist_ok=True)
        (self.home / "daemon.json").unlink(missing_ok=True)
        exe = self.bin / "brindle.exe"
        with open(self.log, "ab") as log:      # appended: a restart keeps the first run's log
            self.daemon = subprocess.Popen([str(exe), "daemon", "--idle-exit"], env=self.env, cwd=self.base,
                                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                                           creationflags=subprocess.CREATE_NO_WINDOW)

        def answers():
            try:
                self.info = json.loads((self.home / "daemon.json").read_text(encoding="utf-8"))
                return self.call("/v1/meta")
            except (OSError, ValueError, KeyError, Failed):
                return None

        self.until("answer from the daemon", 2, answers)
        return f"pid {self.info['pid']}, port {self.info['port']}"

    # The phases, in the app's order

    def reads(self) -> None:
        r = str(self.repo)
        for route, query in (
                ("/v1/meta", None), ("/v1/repos", None), ("/v1/sessions", {"repo": r}), ("/v1/snapshot", {"repo": r}),
                ("/v1/inbox", {"repo": r}), ("/v1/goal", {"repo": r}), ("/v1/config", {"repo": r}),
                ("/v1/user-settings", None), ("/v1/debug", None), ("/v1/doctor", {"repo": r}),
                ("/v1/providers/installed", None), ("/v1/providers/usable", {"repo": r}),
                ("/v1/providers/{provider}/preflight", {"repo": r}), ("/v1/providers/{provider}/connection", {"repo": r}),
                ("/v1/cloud/options", None), ("/v1/account", {"repo": r}), ("/v1/github/connection", None),
                ("/v1/profiles", {"repo": r}), ("/v1/rules", {"repo": r}), ("/v1/routing", {"repo": r}),
                ("/v1/routing/goal", {"repo": r}), ("/v1/permissions", None), ("/v1/permissions/asks", {"repo": r}),
                ("/v1/permissions/asks/plan", {"repo": r}), ("/v1/permissions/report", {"days": 7}),
                ("/v1/decisions", {"repo": r}), ("/v1/kb/sources", {"repo": r}), ("/v1/kb/search", {"repo": r, "q": "notes"}),
                ("/v1/storage", {"repo": r}), ("/v1/cost", {"repo": r, "days": 7}), ("/v1/usage", {"scope_only": 1}),
                ("/v1/active-ping", None), ("/v1/org-settings", None), ("/v1/org-permissions", None),
                ("/v1/doc-format", {"level": "user"}), ("/v1/review-policies", {"repo": r}),
                ("/v1/integrations/trackers", {"repo": r}), ("/v1/kept-visuals", None), ("/v1/library/folders", None),
                ("/v1/library/people", {"repo": r}), ("/v1/library/work-items", {"ids": FAKE, "repo": r}),
                ("/v1/analysis-docs", {"repo": r}), ("/v1/analysis-docs/topics", {"repo": r}),
                ("/v1/analysis-docs/scopes", {"repo": r}), ("/v1/analysis-docs/results", {"repo": r}),
                ("/v1/analysis-docs/policy", {"repo": r}), ("/v1/analysis-docs/switches", {"repo": r}),
                ("/v1/analysis-docs/export-config", {"repo": r}), ("/v1/analysis-docs/destination", {"repo": r}),
                ("/v1/analysis-docs/session-summary", {"session": FAKE}),
                ("/v1/analysis-docs/map", {"repo": r, "scope_kind": "repo", "scope_id": FAKE, "paths": "[]", "depth": 1})):
            self.hit("GET", route, route.replace("{provider}", "claude"), query=query)

    def settings(self) -> None:
        r = str(self.repo)
        self.hit("PATCH", "/v1/config", body={"scope": "repo", "repo": r, "values": {"max_agents": 2}})
        self.hit("PATCH", "/v1/user-settings", body={"visuals": "on"})
        self.hit("PUT", "/v1/debug", body={"enabled": False})
        self.hit("POST", "/v1/debug/log", body={"source": "sweep", "message": "a line from the action sweep"})
        self.hit("PUT", "/v1/app/theme", body={"theme": "dark"})
        self.hit("PUT", "/v1/routing", body={"repo": r, "scope": "local", "tiers": {"light": ["dev.claude-haiku"]}})
        self.hit("PUT", "/v1/routing/goal", body={"repo": r, "scope": "user", "weights": None})
        fmt = self.hit("GET", "/v1/doc-format", query={"level": "user"})
        self.hit("PUT", "/v1/doc-format", body={"level": "user", "format": (fmt or {}).get("format") if isinstance((fmt or {}).get("format"), dict) else {},
                                                 "version": (fmt or {}).get("version")})
        self.hit("PUT", "/v1/analysis-docs/switches", body={"name": "store", "on": False, "repo": r})
        self.hit("POST", "/v1/active-ping", body={"enabled": False})
        self.hit("POST", "/v1/active-ping/funnel", body={"step": "opened"})
        self.hit("POST", "/v1/profiles", body={"repo": r, "name": "sweeper", "works_like": "developer",
                                               "description": "the action sweep's agent"})
        self.hit("GET", "/v1/profiles/{name}", "/v1/profiles/sweeper", query={"repo": r})
        self.hit("PUT", "/v1/profiles/{name}", "/v1/profiles/sweeper", body={"repo": r, "description": "changed"})
        self.hit("POST", "/v1/decisions", body={"repo": r, "topic": "sweep", "decision": "notes stay short",
                                                "rationale": "a sweep's decision"})
        # Permissions: a rule, a saved action, the preset and groups as they are.
        self.hit("POST", "/v1/permissions", body={"op": "allow", "kind": "bash", "match": "echo sweep"})
        policy = self.hit("GET", "/v1/permissions") or {}
        self.hit("PATCH", "/v1/permissions", body={"unmatched": policy.get("unmatched") or "ask"})
        if policy.get("preset"):
            self.hit("PUT", "/v1/permissions/preset", body={"preset": policy["preset"]})
        self.hit("PUT", "/v1/permissions/groups", body={"groups": policy.get("groups") if isinstance(policy.get("groups"), dict) else {}})
        rule = self.hit("POST", "/v1/permissions/rules", body={"kind": "bash", "match": "echo sweep2", "decision": "allow"})
        rule_id = rule.get("id") if isinstance(rule, dict) and rule.get("id") else FAKE
        self.hit("PUT", "/v1/permissions/rules/{id}", f"/v1/permissions/rules/{rule_id}", body={"label": "sweep"})
        self.hit("POST", "/v1/permissions/rules/{id}/exceptions", f"/v1/permissions/rules/{rule_id}/exceptions",
                 body={"kind": "bash", "match": "echo no"})
        self.hit("DELETE", "/v1/permissions/rules/{id}", f"/v1/permissions/rules/{rule_id}")
        saved = self.hit("POST", "/v1/permissions/saved", body={"kind": "bash", "pattern": "echo sweep3", "decision": "allow"})
        saved_id = saved.get("id") if isinstance(saved, dict) and saved.get("id") else FAKE
        self.hit("PUT", "/v1/permissions/saved/{id}", f"/v1/permissions/saved/{saved_id}", body={"note": "sweep"})
        self.hit("DELETE", "/v1/permissions/saved/{id}", f"/v1/permissions/saved/{saved_id}")
        self.hit("POST", "/v1/permissions/asks/decide", body={"key": FAKE, "scope": "exact", "mode": "once"})
        self.hit("POST", "/v1/permissions/asks/allow-all", body={"repo": r})
        self.hit("POST", "/v1/permissions/asks/unblock", body={"repo": r})
        # Keys: the file store is under this run's BRINDLE_HOME on Windows. A name with no
        # provider check, so a made-up value is stored and nothing is sent anywhere.
        key = "/v1/keys/AZURE_OPENAI_API_KEY"
        self.hit("PUT", "/v1/keys/{name}", key, body={"value": "sweep-not-a-key"})
        self.hit("POST", "/v1/keys/{name}/test", f"{key}/test")
        self.hit("POST", "/v1/keys/{name}/import", f"{key}/import", note="the daemon environment's value")
        opened = self.hit("POST", "/v1/keys/{name}/set", f"{key}/set")
        if isinstance(opened, dict) and opened.get("terminal"):     # an action terminal: typed into over the API
            self.hit("POST", "/v1/terminals/{id}/input", f"/v1/terminals/{opened['terminal']}/input",
                     body={"text": "sweep-typed", "submit": False}, note="the key prompt's")
            self.hit("DELETE", "/v1/terminals/{id}", f"/v1/terminals/{opened['terminal']}", note="the key prompt's")
        self.hit("DELETE", "/v1/keys/{name}", key)
        self.hit("DELETE", "/v1/github/connection")
        self.hit("DELETE", "/v1/providers/{provider}", "/v1/providers/codex")
        self.hit("POST", "/v1/providers/{provider}/use-mine", "/v1/providers/codex/use-mine",
                 body={"path": "C:\\sweep\\codex.exe"})
        self.hit("POST", "/v1/providers/{provider}/preflight", "/v1/providers/claude/preflight",
                 body={"repo": r, "profile": "dev.claude-haiku"})

    def repos(self) -> None:
        self.hit("POST", "/v1/repos/open", body={"path": str(self.repo2), "init": True})
        self.hit("POST", "/v1/repos/git-identity", body={"repo": str(self.repo2), "name": "brindle sweep",
                                                         "email": "sweep@brindle.invalid"})
        (self.base / "clones").mkdir()
        # A local path is refused (https, ssh or git@ only): a tiny public repo, no account and no cost.
        self.hit("POST", "/v1/repos/clone", body={"url": "https://github.com/octocat/Hello-World.git",
                                                  "parent_dir": str(self.base / "clones")})
        self.hit("GET", "/v1/repos")

    def knowledge(self) -> None:
        r = str(self.repo)
        self.hit("POST", "/v1/kb/sources", query={"repo": r}, body={"path": str(self.repo / "docs")})
        sources = self.hit("GET", "/v1/kb/sources", query={"repo": r})
        sid = sources[0].get("id") if isinstance(sources, list) and sources else FAKE
        self.hit("POST", "/v1/kb/sources/{id}/sync", f"/v1/kb/sources/{sid}/sync", query={"repo": r})
        self.hit("GET", "/v1/kb/docs/{id}", "/v1/kb/docs/1", query={"repo": r})
        self.hit("POST", "/v1/kb/sources/{id}/library", f"/v1/kb/sources/{sid}/library", query={"repo": r},
                 body={"dry_run": True})
        self.hit("DELETE", "/v1/kb/sources/{id}/library", f"/v1/kb/sources/{sid}/library", query={"repo": r})
        self.hit("DELETE", "/v1/kb/sources/{id}", f"/v1/kb/sources/{sid}", query={"repo": r})

    def session(self) -> None:
        got = self.hit("POST", "/v1/sessions", body={"repo": str(self.repo), "prompt": TASK, "name": "action sweep",
                                                      "provider": "claude", "watch": False})
        if not isinstance(got, dict) or not got.get("id"):
            raise Failed(f"no session: {json.dumps(got)[:600]}")
        self.root = got["id"]

        def up():
            row = self.agent(self.root)
            if row["status"] == "failed":
                raise Failed(f"the supervisor failed: {row['failed_why']}")
            return row if row["tmux_window"] and row["session_ref"] else None

        row = self.until("supervisor running", 4, up)
        self.root_ws = row["workspace_id"]
        self.hit("POST", "/v1/sessions/attached", body={"root": self.root, "at": time.time()})
        self.hit("POST", "/v1/recovery/viewed", body={"root": self.root})
        self.hit("POST", "/v1/recovery/prioritize", body={"root": self.root})
        worker = self.until("worker", 8, self.worker)
        self.worker_id, self.worker_ws = worker["id"], worker["workspace_id"]

        def reported():
            row = self.worker()
            if row["status"] == "failed":
                raise Failed(f"the worker failed: {row['failed_why']}")
            return row if row["result"] else None

        self.until("report from the worker", WORKER_MINUTES, reported)

    def session_reads(self) -> None:
        r, root, s = str(self.repo), self.root, f"/v1/sessions/{self.root}"
        self.hit("GET", "/v1/sessions", query={"repo": r})
        snap = self.hit("GET", "/v1/snapshot", query={"repo": r})
        self.hit("GET", "/v1/sessions/{root:path}/view", f"{s}/view")
        self.hit("GET", "/v1/agents/{id}", f"/v1/agents/{root}")
        self.hit("GET", "/v1/agents/{id}/transcript", f"/v1/agents/{root}/transcript", query={"after": ""})
        self.hit("GET", "/v1/sessions/{root:path}/tree", f"{s}/tree")
        self.hit("GET", "/v1/sessions/{root:path}/diff", f"{s}/diff")
        self.hit("GET", "/v1/sessions/{root:path}/pr/readiness", f"{s}/pr/readiness")
        self.hit("GET", "/v1/sessions/{root:path}/pr/draft", f"{s}/pr/draft")
        self.hit("GET", "/v1/sessions/{id:path}/visuals", f"{s}/visuals")
        self.hit("GET", "/v1/sessions/{id:path}/visual-offer", f"{s}/visual-offer")
        self.hit("POST", "/v1/sessions/{id:path}/visual-offer", f"{s}/visual-offer", body={"offer": FAKE, "accept": False})
        self.hit("POST", "/v1/sessions/{id:path}/visual-input", f"{s}/visual-input", body={"begin": True})
        self.hit("GET", "/v1/goal", query={"repo": r, "root": root})
        self.hit("GET", "/v1/inbox", query={"repo": r})
        self.hit("GET", "/v1/analysis-docs/session-summary", query={"session": root})
        self.ws("/v1/events", f"/v1/events?since=0&repo={urllib.parse.quote(r)}", seconds=4)
        window = server = None
        for ws in snap if isinstance(snap, list) else []:
            for a in ws.get("agents", []):
                if a.get("id") == root:
                    window, server = a.get("window"), a.get("tmux_server")
        self.ws("/v1/pty_view", "/v1/pty_view", [{"server": server, "target": window, "cols": 100, "rows": 30}])

    def session_actions(self) -> None:
        root, s = self.root, f"/v1/sessions/{self.root}"
        self.hit("POST", "/v1/agents/{id}/peek", f"/v1/agents/{root}/peek", body={"lines": 20})
        self.hit("POST", "/v1/agents/{id}/message", f"/v1/agents/{root}/message", body={"text": "Reply with just OK."})
        # The message box (chat.SUPPORTED is off in the app for now) delivers only to an idle agent.
        self.hit("POST", "/v1/agents/{id}/chat/send", f"/v1/agents/{root}/chat/send", body={"text": "Reply with just OK."},
                 note=self.settled(root, "before chat/send"))
        held = self.hit("POST", "/v1/agents/{id}/chat/queue", f"/v1/agents/{root}/chat/queue", body={"text": "held"})
        mid = (held or {}).get("id") or (held or {}).get("message_id") or FAKE if isinstance(held, dict) else FAKE
        self.hit("DELETE", "/v1/agents/{id}/chat/queue/{message_id}", f"/v1/agents/{root}/chat/queue/{mid}")
        held = self.hit("POST", "/v1/agents/{id}/chat/queue", f"/v1/agents/{root}/chat/queue",
                        body={"text": "Reply with just OK."}, note="again, to send now")
        mid = (held or {}).get("id") or (held or {}).get("message_id") or FAKE if isinstance(held, dict) else FAKE
        self.hit("POST", "/v1/agents/{id}/chat/queue/{message_id}/send-now",
                 f"/v1/agents/{root}/chat/queue/{mid}/send-now", note=self.settled(root, "before send-now"))
        self.hit("POST", "/v1/agents/{id}/attachments", f"/v1/agents/{root}/attachments",
                 body={"name": "sweep.txt", "data_base64": "aGVsbG8K"})
        # The session review's editor refuses an edit while the supervisor is mid-turn.
        self.hit("GET", "/v1/sessions/{root:path}/file", f"{s}/file", query={"path": "NOTES.md"})
        self.hit("PUT", "/v1/sessions/{root:path}/file", f"{s}/file", body={"path": "SWEEP.md", "content": "a sweep\n"},
                 note=self.settled(root, "before the session file edit"))
        made = self.hit("GET", "/v1/sessions/{root:path}/file", f"{s}/file", query={"path": "SWEEP.md"},
                        note="the file just written")
        base = (made or {}).get("blob") or (made or {}).get("base") or (made or {}).get("sha") if isinstance(made, dict) \
            else None
        self.hit("DELETE", "/v1/sessions/{root:path}/file", f"{s}/file", body={"path": "SWEEP.md", "base": base or FAKE},
                 note=self.settled(root, "before the session file delete"))
        self.hit("POST", "/v1/sessions/{root}/rename", f"{s}/rename", body={"name": "action sweep, renamed"})
        self.hit("POST", "/v1/goal", body={"root": root, "goal": "the sweep's goal", "summary": "sweep",
                                           "milestones": [{"title": "notes", "check": "git grep -q Notes -- NOTES.md"}]})
        self.hit("POST", "/v1/goal/check", body={"root": root})
        self.hit("POST", "/v1/goal/enabled", body={"root": root, "enabled": False})
        self.hit("POST", "/v1/goal/plan-offer", body={"root": root, "offer": FAKE, "accept": False})
        self.hit("POST", "/v1/coordinator/undo", body={"repo": str(self.repo), "event": FAKE})
        self.hit("POST", "/v1/sessions/{root}/provider-switch", f"{s}/provider-switch", body={"offer": FAKE, "accept": False})
        self.hit("POST", "/v1/sessions/{root}/transfer", f"{s}/transfer", body={"target_path": str(self.repo2)},
                 note="a real repo's session: refused at once (the scratch phase transfers a scratch one)")
        self.hit("POST", "/v1/sessions/{root}/pause", f"{s}/pause")
        self.hit("POST", "/v1/sessions/{root}/continue", f"{s}/continue")
        term = self.hit("POST", "/v1/terminals/shell", body={"cwd": str(self.repo)})
        tid = term.get("terminal") if isinstance(term, dict) and term.get("terminal") else FAKE
        self.hit("POST", "/v1/terminals/{id}/input", f"/v1/terminals/{tid}/input", body={"text": "echo sweep", "submit": True})
        self.hit("DELETE", "/v1/terminals/{id}", f"/v1/terminals/{tid}")

    def workspace_actions(self) -> None:
        w, wid = f"/v1/workspaces/{self.worker_ws}", self.worker_id
        self.hit("GET", "/v1/agents/{id}", f"/v1/agents/{wid}", note="the worker")
        self.hit("GET", "/v1/workspaces/{id:path}/diff", f"{w}/diff")
        shown = self.hit("GET", "/v1/workspaces/{id:path}/file", f"{w}/file", query={"path": "NOTES.md"})
        base = None
        if isinstance(shown, dict):
            base = shown.get("blob") or shown.get("base") or shown.get("sha")
        text = shown.get("content", "# Notes\n") if isinstance(shown, dict) else "# Notes\n"
        busy = [row["id"] for row in self.rows("SELECT id FROM agents WHERE workspace_id = ? AND dismissed_at IS NULL "
                                                "AND status IN ('starting', 'processing', 'waiting')", self.worker_ws)]
        seen = "; ".join(self.settled(a, "before the workspace file edit") for a in busy) or "no agent busy there"
        self.hit("PUT", "/v1/workspaces/{id:path}/file", f"{w}/file",
                 body={"path": "NOTES.md", "content": str(text) + "edited in the review sheet\n", "base": base or FAKE},
                 note=seen)
        self.hit("POST", "/v1/workspaces/{id:path}/sync", f"{w}/sync")
        self.hit("POST", "/v1/agents/{id}/rewind", f"/v1/agents/{wid}/rewind", body={"to": 1}, job_s=240)
        review = self.hit("POST", "/v1/workspaces/{id:path}/review", f"{w}/review", body={"profile": "review.claude-sonnet.low"})
        reviewer = review.get("reviewer") or review.get("agent") if isinstance(review, dict) else None
        self.hit("POST", "/v1/workspaces/{id:path}/merge", f"{w}/merge", job_s=240)
        live = [row["id"] for row in self.rows("SELECT id FROM agents WHERE workspace_id = ? AND id != ? AND dismissed_at IS NULL "
                                                "AND status NOT IN ('done', 'failed')", self.worker_ws, wid)]
        target = reviewer if isinstance(reviewer, str) else (live[0] if live else wid)
        self.hit("POST", "/v1/agents/{id}/kill", f"/v1/agents/{target}/kill", note="the reviewer, or the rewound worker")
        self.hit("POST", "/v1/agents/{id}/close", f"/v1/agents/{wid}/close", note="the worker")
        self.hit("POST", "/v1/workspaces/{id:path}/remove", f"{w}/remove", body={"force": True, "delete_branch": True})
        self.hit("GET", "/v1/storage", query={"repo": str(self.repo), "fresh": 1}, note="after the worktree's removal")
        self.hit("POST", "/v1/storage/clean", body={"abandoned": True})

    def handover_and_close(self) -> None:
        s = f"/v1/sessions/{self.root}"
        moved = self.hit("POST", "/v1/sessions/{root}/handover", f"{s}/handover", body={"to": "sweep/handed", "note": "n"})
        self.hit("POST", "/v1/sessions/{root}/close", f"{s}/close")
        if isinstance(moved, dict) and moved.get("id") and moved["id"] != self.root:
            self.hit("POST", "/v1/sessions/{root}/close", f"/v1/sessions/{moved['id']}/close", note="the handed-over one")

    def scratch_transfer(self) -> None:
        """A scratch session (the CLI's, started outside any git repo: brindle.scratch.create, as
        `brindle` does there) moved into a real repo with POST /sessions/{root}/transfer."""
        loose = self.base / "loose"
        loose.mkdir()
        made = subprocess.run([sys.executable, "-c", "import sys; from brindle import scratch; from brindle.db import DB; "
                               "print(scratch.create(DB(), sys.argv[1]).path)", str(loose)],
                              env=self.env, cwd=self.base, capture_output=True, encoding="utf-8", errors="replace")
        if made.returncode:
            raise Failed(f"no scratch repo: {made.stderr.strip()[-600:]}")
        path = Path(made.stdout.strip().splitlines()[-1])
        (path / ".brindle").mkdir(exist_ok=True)
        # The sweep repo's config, kept out of the scratch work: transfer commits whatever is loose
        # (git add -A), and the same file then replays onto the target as an empty commit, which
        # scratch.transfer reports as a conflict (see the triage). Ignored here, it is never committed.
        shutil.copyfile(self.repo / ".brindle" / "config.json", path / ".brindle" / "config.json")
        with open(path / ".git" / "info" / "exclude", "a", encoding="utf-8") as exclude:
            exclude.write("/.brindle/config.json\n")
        for key, value in (("user.name", "brindle sweep"), ("user.email", "sweep@brindle.invalid")):
            subprocess.run(["git", "-C", str(path), "config", key, value], check=True)
        (path / "LOOSE.md").write_text("loose work\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(path), "add", "LOOSE.md"], check=True)
        subprocess.run(["git", "-C", str(path), "commit", "-q", "-m", "loose work"], check=True)
        got = self.hit("POST", "/v1/sessions", body={"repo": str(path), "prompt": "Reply with just OK, then stop.",
                                                      "name": "scratch sweep", "provider": "claude", "watch": False},
                       note="a scratch session")
        if not isinstance(got, dict) or not got.get("id"):
            raise Failed(f"no scratch session: {json.dumps(got)[:600]}")
        root = got["id"]
        self.until("scratch supervisor running", 4, lambda: (row := self.agent(root))["tmux_window"] and row)
        self.hit("POST", "/v1/sessions/{root}/transfer", f"/v1/sessions/{root}/transfer",
                 body={"target_path": str(self.repo), "branch": "sweep/from-scratch"}, job_s=JOB_S,
                 note="the scratch session, into the sweep's repo")
        self.hit("POST", "/v1/sessions/{root}/close", f"/v1/sessions/{root}/close", note="the scratch session")

    def unowned(self) -> None:
        """Routes about things this run has none of (a plan, a visual, a shared design, an inbox
        item ...), or that a cloud account backs: each answers its own refusal, which must not be a 5xx."""
        r, f = str(self.repo), FAKE
        calls = [
            ("POST", "/v1/account/logout", None), ("POST", "/v1/inbox/read", {"item_keys": [f]}),
            ("POST", "/v1/inbox/{id}/{action}", {}), ("POST", "/v1/handovers/{id}", {"choice": "wait"}),
            ("POST", "/v1/github/credential", {"action": "get", "request": "protocol=https\nhost=example.invalid\n"}),
            ("PUT", "/v1/org-settings", {"name": "x", "value": True}), ("PUT", "/v1/org-permissions/policy", {}),
            ("PUT", "/v1/org-permissions/role-assignment", {}), ("PUT", "/v1/review-policies", {"repo": r}),
            ("POST", "/v1/review-policies/draft-impact", {"repo": r, "policies": []}),
            ("PUT", "/v1/integrations/trackers/settings", {}), ("POST", "/v1/integrations/trackers/{tracker}/test", {}),
            ("DELETE", "/v1/integrations/trackers/{tracker}", {}),
            ("PUT", "/v1/analysis-docs/destination", {"repo": r, "kind": "folder", "target": str(self.base / "out")}),
            ("DELETE", "/v1/analysis-docs/destination", {"repo": r}),
            ("GET", "/v1/analysis-docs/{id}", None), ("DELETE", "/v1/analysis-docs/{id}", {}),
            ("POST", "/v1/analysis-docs/{id}/export", {"format": "md", "destination": "download"}),
            ("PUT", "/v1/analysis-docs/{id}/folder", {"scope": "personal", "folder": f}),
            ("POST", "/v1/analysis-docs/{id}/share", {"scope": "user"}), ("DELETE", "/v1/analysis-docs/{id}/share", {"scope": "user"}),
            ("POST", "/v1/library/folders", {"scope": "personal", "name": "sweep"}),
            ("POST", "/v1/library/docs/bulk", {"action": "delete", "ids": [f], "repo": r}),
            ("POST", "/v1/library/docs/export", {"ids": [f], "format": "md", "destination": "download", "repo": r}),
            ("GET", "/v1/kept-visuals/{id}", None), ("GET", "/v1/kept-visuals/{id}/html", None),
            ("POST", "/v1/visuals/{id}/answer", {"rev": 1, "option": "a"}), ("POST", "/v1/visuals/{id}/dismiss", {"rev": 1}),
            ("POST", "/v1/visuals/{id}/keep", {}), ("DELETE", "/v1/visuals/{id}/keep", {}),
            ("POST", "/v1/visuals/{id}/read", {"rev": 1}), ("GET", "/v1/visuals/{id}/r/{n}", None),
            ("POST", "/v1/visuals/{id}/snapshot", {"rev": 1, "html": "<p>x</p>", "destination": "download"}),
            ("POST", "/v1/share-links/design", {"token": f}),
            # holds, jobs and launch settings are an agent's own; over TCP (Windows) they must refuse the app.
            ("POST", "/v1/holds", {}), ("POST", "/v1/holds/app", {}), ("POST", "/v1/holds/{id}/wait", {}),
            ("POST", "/v1/holds/{id}/end", {}), ("POST", "/v1/holds/{id}/supervise", {}),
            ("POST", "/v1/launch-env", {"agent_id": f}),
            ("POST", "/v1/jobs/reserve", {"owner_agent_id": f, "argv": ["git", "--version"], "request_key": "sweep"}),
            ("GET", "/v1/jobs/{job_id}", None), ("POST", "/v1/jobs/{job_id}/kill", {}),
            ("POST", "/v1/jobs/{job_id}/receipt", {"action": "acknowledge"}),
        ]
        schema = json.loads(SCHEMA.read_text(encoding="utf-8"))["routes"]
        cloud = ("/v1/plans/{id}", "/v1/library/designs/{id}", "/v1/shared-designs/{doc_id}")
        for route in schema:
            if route["path"].startswith(cloud):
                calls.append((route["method"], route["path"], None if route["method"] == "GET" else {"rev": 1, "repo": r}))
        for method, route, body in calls:
            path = re.sub(r"\{tid:int\}|\{n:int\}|\{n\}", "1", route)
            path = path.replace("{tracker}", "linear")
            path = re.sub(r"\{[^}]+\}", f, path)
            self.hit(method, route, path, body=body, query={"repo": r} if method == "GET" else None)
        self.ws("/v1/visuals/{id}/live", f"/v1/visuals/{f}/live", seconds=4)

    def practice(self) -> None:
        got = self.hit("POST", "/v1/demo")
        if not isinstance(got, dict) or not got.get("id"):
            raise Failed(f"no practice run: {json.dumps(got)[:600]}")
        self.until("the practice run's supervisor", 4, lambda: (self.agent(got["id"])["tmux_window"] or
                                                                 self.agent(got["id"])["status"] == "failed"))
        self.hit("DELETE", "/v1/demo")

    def restart(self) -> None:
        stop = subprocess.run([str(self.bin / "brindle.exe"), "daemon", "stop"], env=self.env, cwd=self.base,
                              capture_output=True, encoding="utf-8", errors="replace")
        pid = self.info.get("pid")
        try:
            self.daemon.wait(WAIT_S)
            gone = f"exited {self.daemon.returncode}"
        except subprocess.TimeoutExpired:
            gone = "still running"
        self.restart_note = (f"`brindle daemon stop` exited {stop.returncode} "
                             f"({redacted((stop.stdout + stop.stderr).strip())[-300:]}); daemon pid {pid} {gone}")
        print("     " + self.restart_note, flush=True)
        if gone == "still running":
            raise Failed(self.restart_note)
        self.daemon = None
        # The second daemon gets a Claude config of its own (empty, so brindle's isolated home isn't in
        # use and claude_global_config() follows CLAUDE_CONFIG_DIR): its trust write touches no file the
        # VM's other runs share. The workers are all gone by now; none needs the real sign-in.
        claude = self.base / "claude-config"
        claude.mkdir()
        (claude / ".claude.json").write_text("{}\n", encoding="utf-8")
        self.env.update(CLAUDE_CONFIG_DIR=str(claude), BRINDLE_CLAUDE_CONFIG_HOME=str(self.base / "claude-home"))
        started = self.start_daemon()
        self.restart_note += f"; started again: {started}"
        self.hit("GET", "/v1/meta", note="after the restart")
        self.hit("GET", "/v1/sessions", query={"repo": str(self.repo)}, note="after the restart")
        self.hit("GET", "/v1/snapshot", query={"repo": str(self.repo)}, note="after the restart")
        self.hit("POST", "/v1/providers/{provider}/trust", "/v1/providers/claude/trust", body={"repo": str(self.repo)},
                 note="into this run's own Claude config")
        lock = claude / ".claude.json.lock"
        self.restart_note += (f"; the trust call left {lock.name} behind" if lock.exists()
                              else f"; no {lock.name} left behind")
        if lock.is_dir():
            lock.rmdir()        # this run's own

    # The report

    def routes(self) -> list[dict]:
        """Every schema route, with its calls, or skipped or not called and why."""
        out = []
        for route in json.loads(SCHEMA.read_text(encoding="utf-8"))["routes"]:
            key = (route["method"], route["path"])
            calls = [c for c in self.calls if (c["method"], c["route"]) == key]
            row = {"method": key[0], "route": key[1]}
            if calls:
                row["calls"] = calls
                if any(failed(c) for c in calls):
                    row["outcome"] = "fail"
                elif any(0 < c.get("status", 0) < 400 for c in calls):
                    row["outcome"] = "ok"
                else:       # every call refused: the handler's own work never ran, so it isn't exercised
                    first = calls[0]
                    row["outcome"] = "refused"
                    row["why"] = f"not exercised: {first.get('status')} {first.get('code')}: {first.get('message') or ''}"[:300]
            elif key in SKIPPED:
                row["outcome"], row["why"] = "skipped", SKIPPED[key]
            else:
                row["outcome"], row["why"] = "not_called", "its phase stopped before it: see phases"
            out.append(row)
        return out


def failed(call: dict) -> bool:
    return (call.get("status", 0) >= 500 or call.get("status") == 0 or call.get("code") == "internal"
            or (call.get("job") or {}).get("code") == "internal")


def in_vm(commit: str, keep: bool) -> int:
    sweep = Sweep(commit)
    try:
        sweep.step("a clean BRINDLE_HOME and fresh git repos", sweep.make_repo)
        sweep.step("the daemon runs natively", sweep.start_daemon)
        sweep.phase("reads", sweep.reads)
        sweep.phase("settings", sweep.settings)
        sweep.phase("repos", sweep.repos)
        sweep.phase("knowledge", sweep.knowledge)
        sweep.phase("unowned and cloud-backed routes", sweep.unowned)
        sweep.phase("a session whose supervisor assigns a worker", sweep.session)
        if sweep.root:
            sweep.phase("the session's reads", sweep.session_reads)
            sweep.phase("the session's actions", sweep.session_actions)
        if sweep.worker_ws:
            sweep.phase("the worker's workspace", sweep.workspace_actions)
        if sweep.root:
            sweep.phase("handover and close", sweep.handover_and_close)
        sweep.phase("a scratch session moves into a real repo", sweep.scratch_transfer)
        sweep.phase("a practice run starts and ends", sweep.practice)
        sweep.phase("the daemon stops and starts again", sweep.restart)
    except Failed:
        pass
    finally:
        # Python quotes each frame's source line (and carets) under it, 4 spaces in: left out, as the
        # frames and the exception say where and what. The code it quotes is the repo's own.
        tail = "\n".join(line for line in sweep.logged(0).splitlines()[-30:] if not re.match(r"    \S", line))
        everything = frames(sweep.logged(0))
        sweep.stop()
        if sweep.daemon is not None:        # stopped, but Windows keeps its database open until it has gone
            try:
                sweep.daemon.wait(WAIT_S)
            except subprocess.TimeoutExpired:
                print(f"the daemon (pid {sweep.daemon.pid}) is still exiting; its files may be left", flush=True)
        if keep:
            print(f"kept {sweep.base}")
        else:
            # The agents' processes let go of the database a moment after their panes close.
            sweep.daemon = None

            def quiet(remove, path, error):     # writable's second try, without its note: tried again
                try:
                    os.chmod(path, 0o700)
                    remove(path)
                except OSError:
                    pass

            def gone():
                shutil.rmtree(sweep.base, onexc=quiet)
                return not sweep.base.exists()
            try:
                sweep.until("the run's files to be free", 1, gone)
            except (Failed, OSError):
                shutil.rmtree(sweep.base, onexc=writable)       # says what is left
    print(MARK + json.dumps(redacted({
        "commit": commit, "setup": sweep.steps, "phases": sweep.phases, "restart": sweep.restart_note,
        "routes": sweep.routes(), "daemon_log_tracebacks": everything, "daemon_log_tail": tail})))
    return 0


# -- on the Mac -----------------------------------------------------------------------------------


def app_routes() -> tuple[set[tuple[str, str]], list[str]]:
    """The schema routes the app's own code names (app/src, tests aside), and its paths that match none."""
    routes = json.loads(SCHEMA.read_text(encoding="utf-8"))["routes"]

    def segments(path: str) -> list[str]:
        return [("X" if s.startswith("{") else s) for s in path.strip("/").split("/")]

    def same(app: list[str], route: list[str]) -> bool:
        """Segment by segment, an X (an id, or the app's computed tail) matching anything."""
        return len(app) == len(route) and all(a == b or "X" in (a, b) for a, b in zip(app, route))

    compiled = [(r["method"], r["path"], segments(r["path"])) for r in routes]
    said, unmatched = set(), []
    # The client's this.get(...) and activePing.ts's own get/post helpers. Paths an engine reply
    # names (an Inbox item's or a preflight item's action) aren't in the app's code to find.
    calls = re.compile(r"(?<![\w.])(?:this\.)?(get|post|put|patch|delete|postInbox)(?:<[^()]*?>)?\(\s*[`\"']([/$][^`\"']+)")
    for file in (REPO / "app" / "src").rglob("*.ts*"):
        if ".test." in file.name or "test" in file.relative_to(REPO / "app" / "src").parts:
            continue
        text = file.read_text(encoding="utf-8")
        for verb, raw in calls.findall(text):
            method = {"postInbox": "POST", "delete": "DELETE"}.get(verb, verb.upper())
            path = raw.replace("${this.sessionPath(root)}", "/sessions/X").replace("${this.workspacePath(workspaceId)}",
                                                                                     "/workspaces/X")
            path = re.sub(r"\$\{[^}]*\}", "X", path)
            path = "/v1" + re.sub(r"\$\{.*$", "", path).split("?")[0]   # a nested template's query: cut
            hits = [(m, p) for m, p, segs in compiled if m == method and same(segments(path), segs)]
            said.update(hits)
            if not hits:
                unmatched.append(f"{method} {path} ({file.relative_to(REPO)})")
        for m, p, _ in compiled:       # a WebSocket the app opens by its URL
            if m == "WS" and p.replace("/v1", "") in text.replace("${encodeURIComponent(id)}", "{id}"):
                said.add((m, p))
    return said, sorted(set(unmatched))


def main() -> int:
    if sys.argv[1:2] == ["--in-vm"]:
        return in_vm(sys.argv[2], "--keep" in sys.argv)
    flags = [f for f in sys.argv[1:] if f == "--keep"]
    sys.path.insert(0, str(REPO / "scripts"))
    import winvm_run

    dirty = subprocess.run(["git", "-C", str(REPO), "status", "--porcelain", "--", "src", "scripts", "pyproject.toml",
                            f":!{REPORT.relative_to(REPO)}"], capture_output=True, text=True, check=True).stdout
    if dirty:
        sys.exit("commit these first: the VM gets HEAD, and the report names its commit\n" + dirty)
    commit = subprocess.run(["git", "-C", str(REPO), "rev-parse", "HEAD"], capture_output=True, text=True,
                            check=True).stdout.strip()
    REPORT.unlink(missing_ok=True)       # a run that sends no report leaves none behind
    remote = winvm_run.remote_dir(REPO)
    winvm_run.sync(REPO, remote)
    command = (f"cd {remote}; uv sync --quiet --python {winvm_run.PYTHON}; "
               f"if ($LASTEXITCODE) {{ exit 1 }}; $env:PYTHONUTF8 = '1'; "
               f".venv\\Scripts\\python.exe scripts\\windows\\action_sweep.py --in-vm {commit} {' '.join(flags)}; "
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
    said, unmatched = app_routes()
    for row in report["routes"]:
        row["app_calls"] = (row["method"], row["route"]) in said
    outcomes = [row["outcome"] for row in report["routes"]]
    report["summary"] = {k: outcomes.count(k) for k in ("ok", "refused", "fail", "skipped", "not_called")}
    report["summary"]["app_routes"] = sum(row["app_calls"] for row in report["routes"])
    report["summary"]["app_routes_not_called"] = [f"{r['method']} {r['route']}" for r in report["routes"]
                                                  if r["app_calls"] and r["outcome"] == "not_called"]
    report["summary"]["app_routes_not_exercised"] = [f"{r['method']} {r['route']}" for r in report["routes"]
                                                     if r["app_calls"] and r["outcome"] == "refused"]
    report["app_paths_matching_no_route"] = unmatched
    REPORT.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"{report['summary']}. Wrote {REPORT.relative_to(REPO)}")
    stopped = [p["name"] for p in report["phases"] if not p["ok"]] + [s["name"] for s in report.get("setup", [])
                                                                     if isinstance(s, dict) and not s.get("ok", True)]
    if stopped:
        print(f"phases or setup that stopped: {stopped}")
    return 1 if stopped else 0


if __name__ == "__main__":
    sys.exit(main())
