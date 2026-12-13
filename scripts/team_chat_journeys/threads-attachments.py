"""The threads-attachments journey's stand-ins."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import team_chat_e2e as tc
import team_chat_scripted_owner as scripted
from team_chat_journeys import Driver, checkout


class StandIns(Driver):
    def actions(self) -> dict:
        """This journey's driver actions, by their path (serve adds them)."""
        return {"/third": self.third, "/reads": self.reads, "/team": self.team, "/project": self.project,
                "/inbox": self.inbox, "/person-events": self.person_events, "/supervisor-file": self.supervisor_file,
                "/file-ask": self.file_ask, "/offered": self.offered}

    def third(self, body: dict) -> dict:
        """The seed's third person (``outsider``) joins the organization through the server's own invite, as
        team_chat_e2e's c1 does: someone in it and in none of its conversations. Once per run."""
        if not getattr(self, "third_joined", False):
            invite = self._org("owner", "POST", "/invites", {"email": "outsider@example.com"})
            status, got = tc.http("POST", f"{self.seed['base']}/invites/accept",
                                  self.seed["users"]["outsider"]["access_token"],
                                  {"invite_code": invite["invite_code"]})
            if status != 200:
                raise tc.Failed(f"outsider's accept: HTTP {status} {got}")
            self.third_joined = True
        return {"sub": "outsider"}

    def _org(self, user: str, method: str, path: str, body: dict | None = None) -> dict:
        """The server's organization route ``/orgs/<org><path>`` for ``user``."""
        status, got = tc.http(method, f"{self.seed['base']}/orgs/{self.org}{path}",
                              self.seed["users"][user]["access_token"], body)
        if status != 200:
            raise tc.Failed(f"the server's {method} /orgs/<org>{path} for {user}: HTTP {status} {got}")
        return got

    def reads(self, body: dict) -> dict:
        """Whether ``user`` may read ``conv`` on the server, and the texts they get: the view of someone with
        no screen here (the third person), or an admin's own answer."""
        status, got = tc.http("GET", f"{self.seed['base']}/orgs/{self.org}/chat/conversations/{body['conv']}/messages",
                              self.seed["users"][body["user"]]["access_token"], None,
                              {"X-Brindle-Device-Id": f"team-chat-journey-{body['user']}"})
        texts = [m.get("text") or "" for m in got.get("messages") or []] if status == 200 else []
        return {"status": status, "texts": texts}

    def inbox(self, body: dict) -> dict:
        """``user``'s Inbox feed as the server gives it (GET /me/inbox): what their machine reads."""
        status, got = tc.http("GET", f"{self.seed['base']}/me/inbox", self.seed["users"][body["user"]]["access_token"],
                              None, {"X-Brindle-Device-Id": f"team-chat-journey-{body['user']}"})
        if status != 200:
            raise tc.Failed(f"the server's GET /me/inbox for {body['user']}: HTTP {status} {got}")
        return {"items": got.get("items") or []}

    def person_events(self, body: dict) -> dict:
        """The keys of the ``inbox`` events in ``user``'s person log (GET /me/events): how a new Inbox row
        reaches their machine as it happens (spec.md 5.9)."""
        after, keys = 0, []
        while True:
            page = self.server(body["user"], "GET", f"/me/events?after={after}")
            events = [e for e in page.get("events") or [] if isinstance(e, dict) and isinstance(e.get("seq"), int)]
            keys += [e.get("key") for e in events if e.get("t") == "inbox"]
            if not page.get("more") or not events:
                return {"inbox": keys}
            after = max(e["seq"] for e in events)

    def team(self, body: dict) -> dict:
        """A team of the organization, made by its admin, with the third person in it (as c1's members add)."""
        self.third({})
        made = self._org("owner", "POST", "/teams", {"name": body["name"]})
        team = made.get("team_id") or made.get("id") or (made.get("team") or {}).get("id")
        self._org("owner", "PUT", "/members/outsider/team", {"team": team})
        return {"team": team, "name": body["name"]}

    def project(self, body: dict) -> dict:
        """A project of ``who``'s machine: a repository whose origin is ``https://<address>.git``, with one
        commit, in that daemon's home (a run's own folder is a temp folder, which the project list leaves
        out), opened through the daemon as the app's Open a folder does (POST /v1/repos/open)."""
        d = self.run.daemons[body.get("who") or "owner"]
        (d.home / "projects").mkdir(exist_ok=True)
        root = checkout(d.home / "projects", body["name"], body["address"])
        if subprocess.run(["git", "rev-parse", "-q", "--verify", "HEAD"], cwd=str(root), capture_output=True).returncode:
            made = subprocess.run(["git", "-c", "user.name=journey", "-c", "user.email=journey@localhost", "-c",
                                   "commit.gpgSign=false", "commit", "--allow-empty", "-qm", "start"],
                                  cwd=str(root), capture_output=True, text=True)
            if made.returncode:
                raise tc.Failed(f"the first commit in {root.name}: {made.stderr.strip()}")
        opened = d.api("POST", "/repos/open", {"path": str(root)})
        return {"repo_root": opened["repo_root"], "name": body["name"]}

    def supervisor_file(self, body: dict) -> dict:
        """A supervisor of the owner's posts a file from its worktree to ``conv`` (UC-82), through the owner's
        daemon (team_chat_e2e._supervisor_file): its answer, and the refusal of a path outside the worktree."""
        return self.owner.api("POST", "/team-chat-slice/supervisor-file", body)

    # What the session's Bash call runs (ask.sh): the agent's own verb call, as its MCP tool makes it, once
    # its session is offered to the channel (until then the verb refuses: a minute at most).
    ASK = """import sys, threading, time
from brindle import chat_verbs
conv, text, name = sys.argv[1:4]
end = time.monotonic() + 60
while True:
    try:
        print(chat_verbs.team_post_message({"channel": conv, "kind": "update", "text": text, "files": [name]}))
        break
    except chat_verbs.VerbError as e:
        if "offered session" not in str(e) or time.monotonic() > end:
            print(f"refused: {e}")
            break
        threading.Event().wait(1)
"""

    def file_ask(self, body: dict) -> dict:
        """A real session of the owner's (the scripted Claude Code, tests/fixtures/scripted_claude/file-ask.json)
        linked to ``conv``, whose Bash call runs ``../ask.sh`` (in the run's folder, written before the session
        starts) from its repository: it writes ``name`` with ``content`` in the session's worktree and posts it
        to ``conv`` with ``text`` through the agent's own verb call (chat_verbs.team_post_message), its answer
        in ``ask.out`` there."""
        import shlex

        q = shlex.quote
        (self.owner.work / "ask.py").write_text(self.ASK)
        (self.owner.work / "ask.sh").write_text(
            f"printf '%s' {q(body['content'])} > {q(body['name'])}\n"
            f"PYTHONPATH={q(str(tc.ROOT / 'src'))} {q(sys.executable)} -P {q(str(self.owner.work / 'ask.py'))} "
            f"{q(body['conv'])} {q(body['text'])} {q(body['name'])} > ask.out 2>&1\n")
        return scripted.claude_session(self.owner, {"conv": body["conv"], "prompt": "Post my notes to the channel"})

    def offered(self, body: dict) -> dict:
        """The owner's session ``agent``: the channel it is offered to, if any yet (session_log.offered: a row
        with its channel, read from the owner daemon's database), and what its verb call answered (``said``)."""
        import sqlite3

        db = sqlite3.connect(str(self.owner.home / "brindle.db"))
        try:
            row = db.execute("SELECT conv FROM chat_sessions WHERE root_id=?", (body["agent"],)).fetchone()
        finally:
            db.close()
        out = Path(body["repo"]) / "ask.out"
        return {"conv": row[0] if row else "", "said": out.read_text() if out.exists() else ""}
