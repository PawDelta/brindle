from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_routes_chat import ME, ORG, _verb_session

from brindle import chat_cache
from brindle.daemon import holds, peer
from brindle.pro import auth, chat_link


def test_agent_cache_dispatch_checks_live_policy_and_signin(db, tmp_path, monkeypatch):
    conv = _verb_session(db, tmp_path, monkeypatch, [
        {"t": "message", "seq": 1, "id": "c:1", "at": 1, "by": ME, "text": "cache contents"}])
    link = chat_link.active()
    link.api.pinned_signin = "login"
    monkeypatch.setattr(auth, "signin_generation", lambda: "login")
    chat_cache.set_person(db, ORG, chat_link.SIGNIN, chat_link.signin_key("login"))
    decision = {"org_id": ORG, "sub": ME["sub"], "allowed": True}
    policy = {"settings": {"team_chat": True}, "version": 1, "available": True, "agent_disk_access": decision}
    link.api.settings = lambda: policy
    app = Starlette(routes=holds.ROUTES)

    async def caller(scope, receive, send):
        scope[peer.PEER_PID] = 42
        await app(scope, receive, send)

    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"boss"} if pid == 42 else set())
    client = TestClient(caller)

    def read(verb="team_cache_read", agent="boss", channel=conv):
        return client.post(f"{holds.PREFIX}/chat/{verb}", json={"agent_id": agent, "args": {"channel": channel}})

    assert read(agent="other").status_code == 403
    response = read()
    assert response.status_code == 200 and "cache contents" in response.json()["text"]
    assert read(channel="other").status_code == 409
    window = chat_cache.window

    def revoke(*args, **kwargs):
        page = window(*args, **kwargs)
        decision["allowed"] = False  # membership changed, settings version did not
        return page

    with monkeypatch.context() as patch:
        patch.setattr(chat_cache, "window", revoke)
        assert read().status_code == 409
    assert read().status_code == 409
    assert "cache contents" in read("team_list").json()["text"]
    decision["allowed"] = True
    for change in ({"sub": "someone_else"}, {"org_id": "another"}, {"allowed": 1}):
        policy["agent_disk_access"] = {**decision, **change}
        assert read().status_code == 409
    policy["agent_disk_access"] = decision
    with monkeypatch.context() as patch:
        patch.setitem(policy, "settings", {"team_chat": "true"})
        assert read().status_code == 409
        patch.setitem(policy, "settings", {"team_chat": True, "agent_disk_access": decision})
        patch.delitem(policy, "agent_disk_access")
        assert read().status_code == 409

    def unavailable():
        raise OSError("offline")

    with monkeypatch.context() as patch:
        patch.setattr(link.api, "settings", unavailable)
        assert read().status_code == 409
    link.members.remove(conv)
    assert read().status_code == 409
    link.members.add(conv)
    assert read().status_code == 200
    monkeypatch.setattr(auth, "signin_generation", lambda: "new login")
    assert read().status_code == 409
