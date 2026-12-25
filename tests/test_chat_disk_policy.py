import asyncio

from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_routes_chat import ME, ORG, ThreadApi, _verb_session, signed_in, synced

from brindle import chat_cache, chat_verbs, permissions
from brindle.daemon import holds, peer
from brindle.pro import auth, chat_link, session_log


def _messages(text):
    return [{"t": "message", "seq": i, "id": f"c:{i}", "at": i, "by": ME, "text": f"{text} {i}"}
            for i in range(1, 52)]


def _allowed_lead(db, tmp_path, monkeypatch):
    """An offered lead whose person the live policy allows: its linked channel, the link, the policy the
    server answers with, and ``call``, which runs a verb through the daemon's own route."""
    conv = _verb_session(db, tmp_path, monkeypatch, _messages("cache contents"))
    link = chat_link.active()
    link.api.convs[conv] = {"links": [chat_cache.repo_address(str(tmp_path))]}
    link.api.pinned_signin = "login"
    monkeypatch.setattr(auth, "signin_generation", lambda: "login")
    chat_cache.set_person(db, ORG, chat_link.SIGNIN, chat_link.signin_key("login"))
    decision = {"org_id": ORG, "sub": ME["sub"], "allowed": True}
    policy = {"settings": {"team_chat": True}, "version": 1, "available": True, "agent_disk_access": decision,
              "agent_disk_conversation_ids": [conv]}
    link.api.settings = lambda: policy
    app = Starlette(routes=holds.ROUTES)

    async def caller(scope, receive, send):
        scope[peer.PEER_PID] = 42
        await app(scope, receive, send)

    monkeypatch.setattr(peer, "caller_agents", lambda pid: {"boss"} if pid == 42 else set())
    client = TestClient(caller)

    def call(verb, agent="boss", **args):
        return client.post(f"{holds.PREFIX}/chat/{verb}", json={"agent_id": agent, "args": args})

    return conv, link, policy, call


def test_agent_cache_dispatch_checks_live_policy_and_signin(db, tmp_path, monkeypatch):
    conv, link, policy, call = _allowed_lead(db, tmp_path, monkeypatch)
    decision = policy["agent_disk_access"]

    def read(**options):
        return call("team_list", **{"area": "chat", "channel": conv, "what": "saved", "limit": 50, **options})

    assert read(agent="other").status_code == 403
    response = read()
    first = response.json()["text"]
    assert f"chat:{conv}:51 " in first and f"chat:{conv}:1 " not in first
    cursor = first.splitlines()[-1].removeprefix("cursor=")
    older = read(cursor=cursor).json()["text"]
    assert f"chat:{conv}:1 " in older and f"chat:{conv}:2 " not in older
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


def test_saved_thread_pages_and_full_messages_outside_linked_channel(db, tmp_path, monkeypatch):
    from brindle import mcp_server

    conv, link, policy, call = _allowed_lead(db, tmp_path, monkeypatch)
    dm = "d" * 32
    policy["agent_disk_conversation_ids"].append(dm)
    post = {**_messages("post")[0], "text": "x" * 2000 + "!"}
    replies = _messages("reply")[:2]
    replies[0]["text"] = "first\n  " + "y" * 2000
    chat_cache.keep_created(db, ORG, {"conv": dm, "type": "dm", "name": "Bea"})
    synced(db, dm, [post])
    chat_cache.apply_thread(db, ORG, dm, 1, {"root": post, "replies": replies})
    link.api.log[dm], link.api.types[dm], link.api.members[dm] = [post], "dm", True
    link.members.add(dm)

    def post_to_daemon(path, body, seconds):
        response = call(path.removeprefix(chat_verbs.PATH), agent=body["agent_id"], **body["args"])
        return response.status_code, response.json()

    monkeypatch.setenv("BRINDLE_AGENT_ID", "boss")
    monkeypatch.setattr(holds, "post", post_to_daemon)

    def saved(**options):
        args = {"area": "chat", "what": "saved", "channel": dm, **options}
        return asyncio.run(mcp_server.mcp.call_tool("team_list", args)).content[0].text

    root = f"chat:{dm}:1"
    assert root in saved()
    newest = saved(thread=root, limit=1)
    assert f"{root}:2 " in newest and f"{root}:1 " not in newest
    older = saved(thread=root, limit=1, cursor=newest.splitlines()[-1].removeprefix("cursor="))
    assert f"{root}:1 " in older and f"{root}:2 " not in older
    assert post["text"] in saved(id=root)
    assert replies[0]["text"] in saved(id=f"{root}:1")
    assert call("team_list", what="saved", channel=dm, id=f"chat:{conv}:1").status_code == 409
    assert call("team_read", id=f"{root}:1").status_code == 409
    policy["agent_disk_conversation_ids"].remove(dm)
    for options in ({"thread": root}, {"id": root}):
        assert call("team_list", what="saved", channel=dm, **options).status_code == 409


def test_saved_reads_reach_every_visible_chat_for_an_allowed_person_only(db, tmp_path, monkeypatch):
    conv, link, policy, call = _allowed_lead(db, tmp_path, monkeypatch)
    dm, archived, left, withheld = "d" * 32, "a" * 32, "e" * 32, "f" * 32
    policy["agent_disk_conversation_ids"] = [conv, dm, archived, left]      # the server names all but ``withheld``
    for ident, kind, name in ((dm, "dm", "Bea"), (archived, "channel", "old-plans"), (left, "channel", "left"),
                              (withheld, "channel", "withheld")):
        chat_cache.keep_created(db, ORG, {"conv": ident, "type": kind, "name": name})
        synced(db, ident, _messages(name))
        link.api.log[ident], link.api.types[ident] = _messages(name), kind
        link.api.members[ident] = ident != left     # left on the server; delivery hasn't told the link yet
        link.members.add(ident)
    bootstrap, states = link.api.bootstrap, {conv: "active", archived: "archived"}
    home = dict(link.api.convs[conv])

    def with_state():
        boot = bootstrap()
        for row in boot["conversations"]:
            row["state"] = states.get(row["conv"], "active")
            if row["conv"] == conv:
                row.update(home)
        return boot

    link.api.bootstrap = with_state

    def saved(**options):
        return call("team_list", what="saved", **options)

    listed = saved()
    assert listed.status_code == 200, listed.text
    assert {line.split()[0] for line in listed.json()["text"].splitlines()[1:-1]} == {conv, dm, archived}
    first = saved(channel=dm, limit=50).json()["text"]
    assert f"chat:{dm}:51 " in first and f"chat:{dm}:1 " not in first
    older = saved(channel=dm, limit=50, cursor=first.splitlines()[-1].removeprefix("cursor=")).json()["text"]
    assert f"chat:{dm}:1 " in older and f"chat:{dm}:2 " not in older
    assert f"chat:{archived}:51 " in saved(channel="#old-plans").json()["text"]
    assert saved(channel=left).status_code == 409 and saved(channel=withheld).status_code == 409
    assert saved(cursor="5").status_code == 409     # a page's cursor without its chat is not a listing

    # Every other verb still reaches the linked channel only, for the same allowed person.
    ordinary = call("team_list").json()["text"]
    assert conv in ordinary and dm not in ordinary
    for verb, args in (("team_list", {"channel": dm}), ("team_read", {"id": f"chat:{dm}:1"}),
                       ("team_search", {"area": "chat", "query": "Bea", "channel": dm}),
                       ("team_send_work_request", {"channel": dm, "to": "bea", "title": "hi"})):
        assert call(verb, **args).status_code == 409

    # Leaving, archiving or unlinking the repository revokes access even while the local offer lags.
    unlinked = ((link.api.members, conv, False), (states, conv, "archived"), (home, "links", []))

    # Access, membership or the chat's id withdrawn once the answer is built, before it is released, withholds it.
    data = chat_verbs._data
    for args in ({"channel": dm}, {}):
        for state, key, gone in ((policy["agent_disk_access"], "allowed", False), (link.api.members, dm, False),
                                 (policy, "agent_disk_conversation_ids", [conv, archived]), *unlinked):
            built, before = [], state[key]

            def withdraw(lines, state=state, key=key, gone=gone, built=built):
                built.append(lines)
                state[key] = gone
                return data(lines)

            with monkeypatch.context() as patch:
                patch.setattr(chat_verbs, "_data", withdraw)
                assert saved(**args).status_code == 409
            assert built
            state[key] = before
            assert saved(**args).status_code == 200

    for state, key, gone in unlinked:
        with monkeypatch.context() as patch:
            patch.setitem(state, key, gone)
            built = []
            patch.setattr(chat_verbs, "_data", built.append)
            assert [saved(**args).status_code for args in ({}, {"channel": dm})] == [409, 409]
            assert not built

    # A compact bootstrap leaves the authoritative links to the conversation read.
    home.clear()
    assert saved(channel=dm).status_code == 200
    with monkeypatch.context() as patch:
        patch.setitem(link.api.convs[conv], "links", ["github.com/acme/other"])
        assert saved(channel=dm).status_code == 409

    # Without a readable list of ids nothing is read, the linked channel included.
    for ids in (None, conv, [conv, None]):
        with monkeypatch.context() as patch:
            patch.setitem(policy, "agent_disk_conversation_ids", ids)
            assert saved(channel=conv).status_code == 409
    with monkeypatch.context() as patch:
        patch.delitem(policy, "agent_disk_conversation_ids")
        assert saved(channel=conv).status_code == 409

    # A person who is not allowed learns nothing, not even which chats exist.
    policy["agent_disk_access"]["allowed"] = False
    refused = [saved(**args) for args in ({}, {"channel": conv}, {"channel": dm}, {"channel": "no-such-chat"})]
    assert {r.status_code for r in refused} == {409} and len({r.text for r in refused}) == 1
    policy["agent_disk_access"]["allowed"] = True

    # Nor does a session kept to its work request, whoever it runs for.
    session_log.record_request(db, "boss", "req1", conv, ORG, "restricted", seq=1, sub=ME["sub"])
    permissions.set_session_preset("boss", "restricted")
    assert [saved(**args).status_code for args in ({}, {"channel": dm})] == [409, 409]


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
