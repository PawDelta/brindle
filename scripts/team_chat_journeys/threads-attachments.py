"""The threads-attachments journey's stand-ins."""

from __future__ import annotations

import subprocess

import team_chat_e2e as tc
from team_chat_journeys import Driver, checkout


class StandIns(Driver):
    def actions(self) -> dict:
        """This journey's driver actions, by their path (serve adds them)."""
        return {"/third": self.third, "/reads": self.reads, "/team": self.team, "/project": self.project,
                "/inbox": self.inbox, "/person-events": self.person_events}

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
        """A team of the organization, made by its admin, with the third person in it (as c1's members add).
        The third person has opened Team chat once (their machine's first read of it, as a daemon's start
        makes): the server gives a person their handle then, and Members names a person with no name of
        their own by that handle."""
        self.third({})
        self.server("outsider", "GET", "")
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

