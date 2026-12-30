"""`brindle plans build`: the person's one press from a terminal, for a plan nobody else approves."""
import asyncio
from types import SimpleNamespace

import pytest
from typer.testing import CliRunner

from brindle import cli, mcp_server, visual_offers
from brindle.daemon import holds, lifecycle, peer
from brindle.daemon.app import build_app
from test_plans import DECISIONS, ONE, PLAN, _shared, git_session, session  # noqa: F401 - fixtures
from plan_drafts import waiting_draft

TOKEN = "daemon-token"
UNREAD_PID = 2 ** 30            # no process has it, so the real caller check can't read it
PERSON_PID = UNREAD_PID + 1     # a person's: what the real check says of this process depends on who runs it


@pytest.fixture
def draft(db, session):
    visual_offers.person_spoke(db, session[0], "Make a planning doc.")
    return mcp_server.propose_plan(PLAN, decisions=DECISIONS, plan_id=waiting_draft(db)).split()[2]


@pytest.fixture
def daemon(monkeypatch):
    """The daemon's real routes and Guard, in process, behind holds.daemon_connection.
    ``caller`` is the pid the kernel names for the connection; ``statuses`` what was answered."""
    seen = SimpleNamespace(caller=PERSON_PID, statuses=[])
    real = peer.agent_caller
    monkeypatch.setattr(peer, "agent_caller", lambda pid: None if pid == PERSON_PID else real(pid))
    monkeypatch.setattr(lifecycle, "read_info", lambda: {"pid": 1, "token": TOKEN})

    class Connection:
        def __init__(self, seconds):
            pass

        def request(self, method, path, body, headers):
            self.sent = (method, path, body.encode(), headers)

        def getresponse(self):
            method, path, body, headers = self.sent
            messages = []

            async def exchange():
                incoming = [{"type": "http.request", "body": body, "more_body": False}]

                async def receive():
                    if incoming:
                        return incoming.pop()
                    await asyncio.Event().wait()     # the client stays connected

                async def send(message):
                    messages.append(message)

                scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
                         "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": b"",
                         "root_path": "", "server": ("localhost", 80), "client": None, peer.PEER_PID: seen.caller,
                         "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
                await build_app(TOKEN)(scope, receive, send)

            asyncio.run(exchange())
            seen.statuses.append(messages[0]["status"])
            raw = b"".join(m.get("body", b"") for m in messages[1:])
            return SimpleNamespace(status=messages[0]["status"], read=lambda: raw)

        def close(self):
            pass

    monkeypatch.setattr(holds, "daemon_connection", Connection)
    return seen


@pytest.fixture
def person(monkeypatch, daemon):
    """Run as the person at their terminal: no agent's marks, and a stdin they type into."""
    monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)
    monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
    return daemon


def test_builds_a_solo_draft_with_the_recommended_picks(db, draft, person):
    result = CliRunner().invoke(cli.app, ["plans", "build", draft])
    assert result.exit_code == 0, result.output
    assert person.statuses == [200]
    assert db.latest_plan_version(draft)["state"] == "building"
    assert "Org policy" in result.output


@pytest.mark.parametrize("case", [
    pytest.param("an-agent", marks=pytest.mark.variant("an agent with a terminal can't approve as the person")),
    pytest.param("no-terminal", marks=pytest.mark.variant("a process with no agent marks and no terminal can't either")),
    "a-required-reviewer",
    # An agent the command's own check missed: the daemon's Guard is what refuses it.
    "a-caller-the-daemon-cannot-read",
])
def test_build_refuses(db, draft, monkeypatch, request, case):
    if case == "an-agent":    # BRINDLE_AGENT_ID (the session fixture's) is what refuses
        monkeypatch.setattr(cli, "_is_terminal", lambda stream: True)
    elif case == "no-terminal":    # CliRunner's stdin is not a terminal
        monkeypatch.setattr(cli, "_run_by_an_agent", lambda: None)
    elif case == "a-required-reviewer":
        request.getfixturevalue("person")
        _shared(db, draft, {"reviewers": ONE})
    else:
        request.getfixturevalue("person").caller = UNREAD_PID
    result = CliRunner().invoke(cli.app, ["plans", "build", draft])
    assert result.exit_code != 0
    latest = db.latest_plan_version(draft)    # the shared case's fixture already asked for Version 1
    assert latest is None or latest["state"] == "asking"
    # No Library here, so an approval that got as far as `decide` would fail there too: its mark says so.
    held = db.conn.execute("SELECT unconfirmed FROM plan_shares WHERE plan_id=?", (draft,)).fetchone()
    assert held is None or held[0] is None
