"""The settings-off journey's stand-ins: Slack's side, an outside agent's call, a session of the owner's
machine, the organization's settings."""

from __future__ import annotations

import json
import subprocess
import time
import urllib.request
import uuid

import team_chat_e2e as tc
from team_chat_journeys import Driver, checkout


class StandIns(Driver):
    def actions(self) -> dict:
        return {"/slack": self.slack, "/slack-message": self.slack_message, "/agent-request": self.agent_request,
                "/local-session": self.local_session, "/supervisor-post": self.supervisor_post,
                "/settings": self.org_settings}

    def slack(self, body: dict) -> dict:
        """What Slack's side of the local server's fake workspace is (seed["slack"]): the server's base, to
        which Slack's sign-in sends the browser back, and the code Sign in with Slack takes for its user."""
        fake = self.seed.get("slack")
        if not isinstance(fake, dict):
            raise tc.Failed("the local backend's seed has no fake Slack workspace (seed['slack'])")
        return {"base": self.seed["base"], "user_code": fake["user_code"], "team_name": fake["team_name"]}

    def slack_message(self, body: dict) -> dict:
        """A message written in Slack by the fake workspace's user, in the Slack channel ``channel``: the
        event Slack signs and posts to the server."""
        fake = self.seed["slack"]
        signed, headers = tc._slack_signed(fake["signing_secret"], {
            "type": "event_callback", "team_id": fake["team"], "event_id": f"Ev{uuid.uuid4().hex[:12]}",
            "event": {"type": "message", "channel": body["channel"], "user": fake["slack_user"],
                      "text": body["text"], "ts": f"{time.time():.6f}"}})
        req = urllib.request.Request(f"{self.seed['base']}/chat/slack/events", data=signed, method="POST",
                                     headers=headers)
        with urllib.request.urlopen(req, None, tc.PATIENCE) as resp:
            return {"status": resp.status}

    def agent_request(self, body: dict) -> dict:
        """An outside agent, with the token its registration showed once on the owner's screen, asks the
        member for work in the channel ``conv``: the server's answer, whatever it is."""
        handle = (self.member.api("GET", "/chat").get("me") or {}).get("handle")
        status, got = tc.http("POST", f"{self.seed['base']}/chat/agent/send_work_request", body["token"], {
            "to": handle, "channel": body["conv"], "title": body["title"], "text": "Please add an entry for 0.7.",
            "idempotency_key": uuid.uuid4().hex})
        return {"status": status, "body": got}

    def local_session(self, body: dict) -> dict:
        """A supervisor session on the owner's machine that runs no model (team_chat_e2e's slice route), in a
        checkout on branch feat/cache whose address the channel ``conv`` links: the owner's daemon offers it
        there itself, and it shows in the member's Active work. Its root id, tag and address."""
        conv = body["conv"]
        address = f"github.com/acme/cache-{uuid.uuid4().hex[:6]}"
        root = checkout(self.run.work, f"journey-local-{conv}", address)
        for args in (["checkout", "-q", "-b", "feat/cache"],
                     ["-c", "user.name=journey", "-c", "user.email=journey@example.invalid", "commit", "-q",
                      "--allow-empty", "-m", "start"]):
            subprocess.run(["git", *args], cwd=str(root), check=True, capture_output=True)
        linked = self.owner.api("PUT", f"/chat/conversations/{conv}/links", {"repos": [str(root)]})
        if address not in json.dumps(linked.get("links")):
            raise tc.Failed(f"the channel does not link {address}: {linked.get('links')}")
        self.settings(transcripts=True)
        made = self.owner.api("POST", "/team-chat-slice/session", {"repo": str(root), "goal": body.get("goal")})

        def listed():
            got = self.member.api("GET", f"/chat/conversations/{conv}/work")
            return next((s for p in got.get("people") or [] for s in p.get("sessions") or []
                         if s.get("session") == made["root"]), None)

        row = tc.look("the owner's local session to show in the member's Active work", listed, step=tc.SERVER_STEP)
        return {"root": made["root"], "tag": row.get("tag"), "address": address}

    def org_settings(self, body: dict) -> dict:
        """The organization's Team chat settings set to ``body`` (the owner, an admin, through the server):
        a step puts back what it changed on screen, so the next starts from the seed's."""
        self.settings(**body)
        return {"settings": self.server("owner", "GET", "/settings").get("settings")}

    def supervisor_post(self, body: dict) -> dict:
        """The local session posts an update in the channel ``conv`` (team_post_message), as its model would."""
        return self.owner.api("POST", "/team-chat-slice/verb", {"agent": body["root"], "verb": "team_post_message",
                                                                "args": {"channel": body["conv"], "text": body["text"],
                                                                         "kind": "update"}})
