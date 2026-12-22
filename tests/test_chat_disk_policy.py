import asyncio

from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_routes_chat import ME, ORG, ThreadApi, _verb_session, signed_in

from brindle import chat_cache, permissions
from brindle.daemon import holds, peer
from brindle.pro import auth, chat_link, session_log


def test_agent_cache_dispatch_checks_live_policy_and_signin(db, tmp_path, monkeypatch):
    conv = _verb_session(db, tmp_path, monkeypatch, [
        {"t": "message", "seq": i, "id": f"c:{i}", "at": i, "by": ME, "text": f"cache contents {i}"}
        for i in range(1, 52)])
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

    def read(agent="boss", **options):
        args = {"area": "chat", "channel": conv, "what": "saved", "limit": 50, **options}
        return client.post(f"{holds.PREFIX}/chat/team_list", json={"agent_id": agent, "args": args})

    assert read(agent="other").status_code == 403
    response = read()
    first = response.json()["text"]
    assert f"chat:{conv}:51 " in first and f"chat:{conv}:1 " not in first
    cursor = first.splitlines()[-1].removeprefix("cursor=")
    older = read(cursor=cursor).json()["text"]
    assert f"chat:{conv}:1 " in older and f"chat:{conv}:2 " not in older
    assert read(channel=None).status_code == 409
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
    recent = read(what=None, cursor=cursor).json()["text"]
    assert f"chat:{conv}:51 " in recent and f"chat:{conv}:1 " not in recent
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

    def remove_on_server(*args, **kwargs):
        page = window(*args, **kwargs)
        link.api.members[conv] = False  # delivery hasn't told the link yet
        return page

    with monkeypatch.context() as patch:
        patch.setattr(chat_cache, "window", remove_on_server)
        assert read().status_code == 409
    assert conv in link.members and decision["allowed"]

    def unexpected_read(*args, **kwargs):
        raise AssertionError("read began after server membership was withdrawn")

    with monkeypatch.context() as patch:
        patch.setattr(chat_cache, "window", unexpected_read)
        assert read().status_code == 409
    link.api.members[conv] = True
    assert read().status_code == 200

    def settings_event(*args, **kwargs):
        page = window(*args, **kwargs)
        asyncio.run(link.settings_changed())
        return page

    async def same_bootstrap():
        pass    # membership and links are unchanged: only the settings event can refuse the read

    with monkeypatch.context() as patch:
        patch.setattr(link, "refresh", same_bootstrap)
        patch.setattr(chat_cache, "window", settings_event)
        assert read().status_code == 409    # begun under settings that have since changed
    assert read().status_code == 200
    monkeypatch.setattr(auth, "signin_generation", lambda: "new login")
    assert read().status_code == 409
    monkeypatch.setattr(auth, "signin_generation", lambda: "login")
    session_log.record_request(db, "boss", "req1", conv, ORG, "restricted", seq=1, sub=ME["sub"])
    permissions.set_session_preset("boss", "restricted")
    assert read().status_code == 409


def test_disk_policy_is_read_again_on_a_settings_event_and_on_the_interval(monkeypatch):
    link = signed_in(monkeypatch, ThreadApi(convs={}))
    link.expected_sub = ME["sub"]

    async def scenario():
        loop, reads = asyncio.get_running_loop(), asyncio.Queue()

        def settings():
            loop.call_soon_threadsafe(reads.put_nowait, True)
            raise OSError("offline")        # a failed read must not end the monitor

        async def next_read():
            assert await asyncio.wait_for(reads.get(), 5)

        link.api.settings = settings
        monitor = loop.create_task(link._monitor_disk_access())
        try:
            await next_read()
            await link.settings_changed()
            await next_read()
            monkeypatch.setattr(chat_link, "RECHECK", 0)
            await link.settings_changed()   # wakes the wait begun with the long interval
            await next_read()
            await next_read()               # no event since: the interval alone
        finally:
            monitor.cancel()
            await asyncio.gather(monitor, return_exceptions=True)

    asyncio.run(scenario())
