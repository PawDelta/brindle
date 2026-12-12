#!/usr/bin/env python3
"""Team chat in a real browser over real daemons: the journey's screens, two people at once, no fake daemon.

scripts/team_chat_e2e.py runs two brindle daemons against the server repository's code without the app;
app/e2e/chat.e2e.ts drives the app's screens over the fake daemon. This joins them: for each browser engine
it starts the server's local backend and two daemons exactly as team_chat_e2e.py does (its ``Run``), serves
the app with Vite once per daemon (app/e2e/real/vite.config.ts), and runs the Playwright journey in
app/e2e/real/ (app/playwright.real.config.ts, separate from the fake daemon's suite). The owner and the member
each have a browser context on their own daemon, and every step is checked on the other person's screen.

    BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py
    ... --browser chromium          # one engine (default: chromium and webkit)
    ... --write-report              # also write its section into docs/design/team-chat/e2e-report.md
    ... --keep                      # keep the run's folder: server and daemon logs

What no screen does is done here, on request from the journey, through the same routes the e2e driver uses
(``Driver``): a supervisor session's status and log (no model runs), a decision recorded on the owner's
machine for the Library, and an outside agent's work request. A failed or skipped step, or a step missing
from the run, makes the script exit non-zero.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import team_chat_e2e as tc  # noqa: E402

APP = tc.ROOT / "app"
CONFIG = "playwright.real.config.ts"
JOURNEY = "app/e2e/real/team-chat.real.ts"
ENGINES = ("chromium", "webkit")
STEPS = 10                      # the journey's steps, each run in every engine
PARTS = ("1", "2")              # the spec's E2E_PART: steps 1-6, then 7-10, each against a run of its own
SECTION = "## Browser journey (real daemons)"
# A step's title: "<UC ids> [<mock-up screens>] <what is checked>" (spec.md section 1 names both).
TITLE = re.compile(r"^(?P<ucs>UC-\d+(?:, UC-\d+)*) \[(?P<screens>[^\]]+)\] (?P<what>.+)$")
# What the journey found, stated beside the table (spec section 1: every difference, and why).
NOTES = [
    "**brindle, fixed.** Opening a thread asked the server for 200 replies a page, past the server's largest page "
    "(100): the server answered 422, so a reply another member posted never showed in the thread panel (UC-13). "
    "The thread read now asks for the server's page size "
    "(`tests/test_routes_chat.py::test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced`).",
    "**Server, fixed.** A work request's `Message` came without `request`, which server.md gives it "
    "(`\"request\"?`): `message_view` did not copy the row's `req`. The app draws a request's card, with Accept "
    "and Reject, only from `request`, so the member saw the agent's request as a plain message (UC-31, UC-42). "
    "The server's `message_view` now carries it (server branch `fix/chat-message-request`).",
    "**A local run.** The server allows an address 120 signed-in calls a minute (`bearer_ip`). Every device "
    "here is 127.0.0.1, so this run counts that limit per caller (`team_chat_e2e.SERVER_LAUNCHER`), as separate "
    "devices' own addresses would; both people's screens together made about 235 calls in 40 seconds. And the "
    "whole journey at a machine's pace is more than one person's screens make in a minute (the owner's, about "
    "130 calls in 40 seconds), so it runs in two parts, steps 1-6 and 7-10, each against a server and daemons "
    "of its own, as the sections above do. Neither is a difference from the spec.",
    "**Not drawn by the spec.** A direct message's title is \"Direct message\" on both screens, not the other "
    "person's name (`convTitle` in `ChannelHeader.tsx`); spec.md names no title for one.",
]


def checkout(work: Path, name: str, address: str) -> Path:
    """A local repository whose origin is ``https://<address>.git``: a project of the owner's machine."""
    path = work / name
    if not path.exists():
        path.mkdir()
        for args in (["init", "-q"], ["remote", "add", "origin", f"https://{address}.git"]):
            subprocess.run(["git", *args], cwd=str(path), check=True, capture_output=True)
    return path


class Driver:
    """What the journey asks for that no screen does, as team_chat_e2e.py's sections do it."""

    def __init__(self, run: tc.Run) -> None:
        self.run, self.seed = run, run.server.seed
        self.owner, self.member = run.daemons["owner"], run.daemons["member"]
        self.org = self.seed["chat"]["org"]
        self.agent_token = ""

    def server(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        """The server's own answer for ``user``, as this driver's device of theirs."""
        status, got = tc.http(method, f"{self.seed['base']}/orgs/{self.org}/chat{path}",
                              self.seed["users"][user]["access_token"], body,
                              {"X-Brindle-Device-Id": f"team-chat-journey-{user}"})
        if status != 200:
            raise tc.Failed(f"the server's {method} {path} for {user}: HTTP {status} {got}")
        return got

    def settings(self, **on: bool) -> None:
        got = self.server("owner", "GET", "/settings")
        if any((got.get("settings") or {}).get(k) != v for k, v in on.items()):
            self.server("owner", "PUT", "/settings", {**on, "if_version": got.get("version", 0)})

    def session(self, body: dict) -> dict:
        """s3's supervisor session of the owner's, in a repository the channel ``conv`` links: the channel
        links a checkout of the owner's through their daemon, then the session's status and its last turn go
        to the server's own routes as s2's uploader sends them. No model runs."""
        conv, address = body["conv"], "github.com/acme/search"
        root = checkout(self.run.work, f"journey-search-{conv}", address)
        linked = self.owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(root)]})
        if address not in json.dumps(linked.get("links")):
            raise tc.Failed(f"the channel does not link {address}: {linked.get('links')}")
        self.settings(transcripts=True)
        session = f"journey-{uuid.uuid4().hex[:10]}"
        status = {"repo": address, "branch": "feat/cache", "tag": "cache", "goal": "Cache the search index",
                  "state": "working", "conv": conv}
        self.server("owner", "PUT", f"/sessions/{session}", {**status, "event": "start"})
        events = [
            {"v": 1, "masked": 1, "seq": 1, "ts": time.time(), "type": "turn_start", "content": "Cache the search index"},
            {"v": 1, "masked": 1, "seq": 2, "ts": time.time(), "type": "assistant", "content": "Warming the cache.",
             "stop_reason": "end_turn"},
            {"v": 1, "masked": 1, "seq": 3, "ts": time.time(), "type": "turn_end", "reason": "done", "steps": 0},
        ]
        self.server("owner", "POST", f"/sessions/{session}/log",
                    {"first": 1, "events": events, "idempotency_key": uuid.uuid4().hex})
        self.server("owner", "PUT", f"/sessions/{session}", {**status, "event": "milestone", "milestone": "cache warmed"})
        return {"session": session, "tag": "cache", "address": address}

    def decision(self, body: dict) -> dict:
        """A decision recorded on the owner's machine (``brindle decide``), queued for the Library: found in
        the Library from both daemons before it is linked in a message."""
        topic = f"{body.get('topic') or 'cache plan'} {uuid.uuid4().hex[:6]}"
        root = checkout(self.run.work, "journey-library", "github.com/acme-search/search-lib")
        self.owner.api("POST", "/decisions", {"repo": str(root), "topic": topic, "decision": "Keep the cache in Redis",
                                              "rationale": "it is deployed"})

        def found(d: tc.Daemon):
            return next((x for x in d.api("GET", "/analysis-docs").get("docs") or []
                         if topic in str(x.get("title") or "")), None)

        doc = tc.look("the decision to reach the Library from the owner's daemon", lambda: found(self.owner),
                      step=tc.SERVER_STEP)
        tc.look("the decision to reach the Library from the member's daemon", lambda: found(self.member),
                step=tc.SERVER_STEP)
        return {"doc": doc["doc_id"], "title": doc.get("title") or topic}

    def work_request(self, body: dict) -> dict:
        """a3's outside agent, registered by the owner (the organization's admin) with the channel ``conv``
        granted, asks the member for work there with its own token."""
        conv = body["conv"]
        self.settings(outside_agents=True)
        made = self.owner.api("POST", "/chat/agents", {"name": "planner-bot", "grants": {
            "channels": [conv], "chat": True, "work_requests": True, "library": "none", "rules": "none",
            "learnings": "none"}})
        self.settings(agent_work_requests=True)
        handle = (self.member.api("GET", "/chat").get("me") or {}).get("handle")
        status, got = tc.http("POST", f"{self.seed['base']}/chat/agent/send_work_request", made["token"], {
            "to": handle, "channel": conv, "title": body.get("title") or "Add a changelog entry",
            "text": "Please add an entry for 0.7.", "idempotency_key": uuid.uuid4().hex})
        if status != 200:
            raise tc.Failed(f"the agent's send_work_request: HTTP {status} {got}")
        return {"request": got["request"]["id"].removeprefix("request:"), "agent": made["agent"]}

    def channel(self, body: dict) -> dict:
        """The second part's starting point, which the first part made on screen (UC-11): the owner's private
        channel ``name`` with the member in it, made through the owner's daemon."""
        made = self.owner.api("POST", "/chat/conversations", {"type": "channel", "name": body["name"],
                                                              "visibility": "private",
                                                              "members": [{"kind": "person", "id": "member"}]})
        return {"conv": made["conv"]}

    def serve(self) -> ThreadingHTTPServer:
        """A local address the journey posts to: ``/<action>`` with a JSON body, answered with JSON."""
        actions = {"/session": self.session, "/decision": self.decision, "/work-request": self.work_request,
                   "/channel": self.channel}

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:      # noqa: N802 (http.server's name)
                action = actions.get(urllib.parse.urlsplit(self.path).path)
                length = int(self.headers.get("Content-Length") or 0)
                try:
                    if action is None:
                        raise tc.Failed(f"no such action: {self.path}")
                    code, answer = 200, action(json.loads(self.rfile.read(length) or b"{}"))
                except (tc.Failed, OSError, KeyError, ValueError) as e:
                    code, answer = 500, {"error": f"{type(e).__name__}: {e}"}
                raw = json.dumps(answer).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def log_message(self, *args) -> None:
                pass

        httpd = ThreadingHTTPServer((tc.LOCAL, 0), Handler)
        threading.Thread(target=httpd.serve_forever, name="journey-driver", daemon=True).start()
        return httpd


def _steps(report_file: Path) -> list[dict]:
    """Every test of Playwright's JSON report: its title, engine, status and first error."""
    try:
        suites = json.loads(report_file.read_text()).get("suites", [])
    except (OSError, ValueError):
        return []
    found: list[dict] = []

    def walk(suite: dict) -> None:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                results = test.get("results") or [{}]
                error = next((r.get("error") for r in results if r.get("error")), None) or {}
                message = re.sub(r"\x1b\[[0-9;]*m", "", error.get("message") or "").strip()
                found.append({"title": spec.get("title", ""), "engine": test.get("projectName", ""),
                              "status": test.get("status", ""), "error": message})
        for inner in suite.get("suites", []):
            walk(inner)

    for suite in suites:
        walk(suite)
    return found


def _part(engine: str, part: str, keep: bool) -> list[dict]:
    """One part of the journey (the spec's E2E_PART) in ``engine``, against a run of its own: its steps as
    the Playwright report gives them."""
    with tc.Run(keep, per_caller=True) as run:
        for d in run.daemons.values():
            tc.wait_link_settled(d, "connect, subscribe and catch up")
        httpd = Driver(run).serve()
        try:
            with tempfile.TemporaryDirectory(prefix="team-chat-journey-") as tmp:
                report_file = Path(tmp) / "playwright.json"
                env = {**tc._child_env(), "PLAYWRIGHT_JSON_OUTPUT_NAME": str(report_file), "E2E_PART": part,
                       "E2E_ENGINE": f"{engine}-{part}", "E2E_DRIVER": f"http://{tc.LOCAL}:{httpd.server_address[1]}"}
                for name, d in run.daemons.items():
                    env[f"E2E_{name.upper()}_DAEMON"] = f"http://{tc.LOCAL}:{d.port}"
                    env[f"E2E_{name.upper()}_TOKEN"] = d.token
                subprocess.run(["npx", "playwright", "test", "-c", CONFIG, f"--project={engine}",
                                "--reporter=list,json"], cwd=str(APP), env=env, check=False)
                return _steps(report_file)
        finally:
            httpd.shutdown()


def journey(engine: str, keep: bool) -> list[tuple[str, str, str]]:
    """One engine's journey, each of its PARTS against a run of its own (server, store, daemons, ports):
    ``(outcome, step, detail)`` per step, a failed or skipped one, or one missing from the run, a FAIL.

    The server allows an address 120 signed-in calls a minute (``bearer_ip``). Here every device is
    127.0.0.1, so the server counts that limit per caller (team_chat_e2e.SERVER_LAUNCHER), as separate
    devices' own addresses would. And the whole journey at a machine's pace is more than a person's screens
    make in a minute (the owner's, about 130 calls in 40 seconds), so it runs in two parts, as
    team_chat_e2e.py runs each section against a server of its own."""
    results: list[tuple[str, str, str]] = []
    steps: list[dict] = []
    for part in PARTS:
        try:
            steps += _part(engine, part, keep)
        except tc.Failed as e:
            results.append(("FAIL", f"{engine}: part {part} setup", str(e)))
    for s in steps:
        outcome = "PASS" if s["status"] == "expected" else "FAIL"
        detail = "passed" if outcome == "PASS" else (s["status"] + (f": {s['error'].splitlines()[0]}" if s["error"] else ""))
        results.append((outcome, f"{engine}: {s['title']}", detail))
    if len(steps) < STEPS:
        results.append(("FAIL", f"{engine}: the journey", f"{len(steps)} of its {STEPS} steps ran"))
    return results


def write_report(results: list[tuple[str, str, str]]) -> None:
    """The "Browser journey (real daemons)" section of e2e-report.md, in place of the one there, if any."""
    import datetime

    rows = []
    for outcome, name, detail in results:
        engine, _, title = name.partition(": ")
        m = TITLE.match(title)
        ucs, screens, what = (m["ucs"], m["screens"], m["what"]) if m else ("", "", title)
        rows.append(f"| {outcome} | {engine} | {ucs} | {screens} | {what.replace('|', '/')} | {detail.replace('|', '/')} |")
    passed = sum(1 for o, _, _ in results if o == "PASS")
    section = "\n".join([
        SECTION,
        "",
        f"The journey's screens in a real browser, over two real daemons and the server's code (`{JOURNEY}`, "
        f"run by `scripts/team_chat_browser_journey.py`, config `app/{CONFIG}`): no fake daemon. Each engine's "
        "two parts run against a server and two daemons of their own; the owner and the member each have a browser context on their "
        "own daemon, and each step is checked on the other person's screen. Each step names its use cases and the "
        "mock-up screens (spec.md section 1).",
        "",
        f"- Run on {datetime.date.today().isoformat()}; brindle at `{tc._commit(tc.ROOT)}`, the server at "
        f"`{tc._commit(tc.server_repo())}`. {passed} of {len(results)} steps passed.",
        "- Reproduce: `BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py "
        "--write-report`.",
        "",
        "| Result | Engine | UC | Screens | Step | Detail |",
        "|---|---|---|---|---|---|",
        *rows,
        "",
        "### What the run found",
        "",
        *[f"- {note}" for note in NOTES],
        "",
    ])
    text = tc.REPORT.read_text() if tc.REPORT.exists() else ""
    start = text.find(SECTION)
    if start < 0:
        text = text.rstrip("\n") + "\n\n" + section
    else:
        after = text.find("\n## ", start + len(SECTION))
        text = text[:start] + section + (text[after + 1:] if after >= 0 else "")
    tc.REPORT.write_text(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--browser", choices=ENGINES, action="append", help="this engine only (repeatable)")
    parser.add_argument("--keep", action="store_true", help="keep each run's folder and logs")
    parser.add_argument("--write-report", action="store_true",
                        help=f"write the '{SECTION[3:]}' section of docs/design/team-chat/e2e-report.md")
    args = parser.parse_args(argv)
    repo = tc.server_repo()
    if not (repo / "scripts" / "brindle_local_backend.py").exists():
        print(f"the server repository is not at {repo}: set BRINDLE_SERVER_REPO", file=sys.stderr)
        return 1
    results: list[tuple[str, str, str]] = []
    for engine in args.browser or ENGINES:
        results += journey(engine, args.keep)
    if args.write_report:
        write_report(results)
    return tc.report(results)


if __name__ == "__main__":
    raise SystemExit(main())
