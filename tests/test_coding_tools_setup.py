import json

from brindle.coding_tools.gemini import GEMINI
from brindle.coding_tools.provider import CodingProvider
from brindle.daemon import peer
from test_daemon_actions import _send


def test_the_route_saves_what_a_launch_reads_and_keeps_the_rest(brindle_home):
    brindle_home.mkdir(exist_ok=True)
    path = brindle_home / "coding-tools.json"
    path.write_text(json.dumps({"other": {"auth": "x"}, "gemini": {"note": "mine"}}))
    assert _send("PATCH", "/v1/coding-tools/gemini", {"auth": "api_key"})[0] == 200
    code, tool = _send("PATCH", "/v1/coding-tools/gemini", {"trust_worktree": True})
    assert code == 200 and (tool["auth"], tool["trust_worktree"]) == ("api_key", True)
    assert json.loads(path.read_text()) == {
        "other": {"auth": "x"}, "gemini": {"note": "mine", "auth": "api_key", "trust_worktree": True}}
    assert CodingProvider(GEMINI).user_setup() == ("api_key", True)
    code, out = _send("GET", "/v1/coding-tools")
    assert code == 200 and tool in out["tools"]


def test_the_route_refuses_an_agent(brindle_home, monkeypatch):
    monkeypatch.setattr(peer, "agent_caller", lambda pid: "brindle agent w1")
    code, out = _send("PATCH", "/v1/coding-tools/gemini", {"trust_worktree": True}, peer_pid=4242)
    assert code == 403 and out["error"]["code"] == "agent_caller"
    assert CodingProvider(GEMINI).user_setup() == (None, False)


def test_the_route_leaves_a_file_it_cannot_read(brindle_home):
    brindle_home.mkdir(exist_ok=True)
    path = brindle_home / "coding-tools.json"
    path.write_text("{oops")
    code, _ = _send("PATCH", "/v1/coding-tools/gemini", {"auth": "cloud"})
    assert code == 422 and path.read_text() == "{oops"
