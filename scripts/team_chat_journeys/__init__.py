"""The browser journey's driver (scripts/team_chat_browser_journey.py): what a journey asks for that no
screen does. ``Driver`` holds what the journeys share; each journey's own stand-ins are a module of this
package named for the journey, ``<journey>.py``, with a ``StandIns(Driver)`` class whose ``actions()`` are
its driver actions by path. ``serve`` finds every such module by its name, so a new journey adds a file here
and changes no other."""

from __future__ import annotations

import importlib
import json
import pkgutil
import subprocess
import sys
import threading
import time
import urllib.parse
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import team_chat_e2e as tc
import team_chat_scripted_owner as scripted


def checkout(work: Path, name: str, address: str) -> Path:
    """A local repository whose origin is ``https://<address>.git``: a project of the owner's machine. Its
    origin is fetched from a bare repository in ``work`` (scripted.stand_in_origin), never from the address."""
    path = work / name
    if not path.exists():
        path.mkdir()
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=str(path), check=True, capture_output=True)
        scripted.stand_in_origin(path, address, work)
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

    def in_owner(self, code: str, *args: str) -> str:
        """``code`` run in the owner's brindle home: its last line of output."""
        got = subprocess.run([sys.executable, "-c", code, *args], env=self.owner.env(), capture_output=True,
                             text=True, cwd=str(self.owner.home), check=False)
        if got.returncode != 0:
            raise tc.Failed(f"in the owner's brindle home: {got.stderr[-2000:]}")
        lines = got.stdout.strip().splitlines()
        return lines[-1] if lines else ""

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

    def listed(self, conv: str, session: str) -> dict:
        """The owner's ``session`` as the member's Active work of ``conv`` lists it, once it does."""
        def found():
            got = self.member.api("GET", f"/chat/conversations/{conv}/work")
            return next((s for p in got.get("people") or [] for s in p.get("sessions") or []
                         if s.get("session") == session), None)

        return tc.look("the owner's session to show in the member's Active work", found, step=tc.SERVER_STEP)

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
                                                              "visibility": body.get("visibility") or "private",
                                                              "members": [{"kind": "person", "id": "member"}]})
        return {"conv": made["conv"]}

    def serve(self) -> ThreadingHTTPServer:
        """A local address the journey posts to: ``/<action>`` with a JSON body, answered with JSON. The
        actions are the shared ones and every journey module's."""
        actions = {"/session": self.session, "/decision": self.decision, "/work-request": self.work_request,
                   "/channel": self.channel}
        # A real session on the owner's daemon, its Claude Code scripted (team_chat_scripted_owner).
        actions["/claude-session"] = lambda body: scripted.claude_session(self.owner, body)
        for module in pkgutil.iter_modules(__path__):
            more = importlib.import_module(f"{__name__}.{module.name}").StandIns(self.run).actions()
            if twice := sorted(actions.keys() & more.keys()):
                raise tc.Failed(f"{module.name} serves {twice}, already served")
            actions.update(more)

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
