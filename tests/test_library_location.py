"""Settings › Library location: approved plans kept on this Mac (nothing
uploaded, and per account), moving them between here and the servers without
losing or doubling one, and an org's or team's enforced location beating the
person's choice."""
import threading
import time
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from brindle import airgap, bus, model_availability, plans, visual_offers
from brindle.daemon import library_listings, routes_actions
from brindle.pro import analysis_docs as ad
from brindle.pro import auth, credentials, license, local_library, warm_token
from pro_fixtures import BASE, backend, claims, pro_env, sign, signing_key  # noqa: F401 - fixtures
from test_daemon_actions import _send
from test_daemon_api import AUTH, _get
from test_plans import session  # noqa: F401 - fixture
from plan_drafts import waiting_draft

MINE = "GET /analysis-docs?scope_kind=user&scope_id=user_1"
SHARED = [{"kind": "user", "id": "user_1"}, {"kind": "group", "id": "team_1"}]


def sign_in(backend, sub="user_1", features=("analysis_docs",), *, plan="pro", org="org_1"):
    t = backend.issue()
    credentials.default_store().save({
        "access_token": t["access_token"], "refresh_token": t["refresh_token"], "access_expires_at": time.time() + 900,
        "base_url": BASE, "entitlement": sign(backend.key, claims(sub=sub, org_id=org, plan=plan, features=list(features)))})
    license.clear_cache()


@pytest.fixture
def remote(backend, monkeypatch):
    """The fake Library behind every Pro call, signed in with the library feature."""
    backend.switches, backend.uploads = {"store": "off"}, []
    backend.routes["GET /me/analysis-docs/settings"] = lambda f, h: (200, {"switches": backend.switches})
    def put_settings(f, h):
        backend.switches = f["switches"]
        return 200, {"switches": f["switches"]}

    backend.routes["PUT /me/analysis-docs/settings"] = put_settings
    backend.routes["POST /analysis-docs"] = lambda f, h: backend.uploads.append(f) or (200, {"id": "uploaded"})
    monkeypatch.setattr(auth.UrllibTransport, "request", lambda self, *a: backend.request(*a))
    sign_in(backend)
    return backend


def sent(remote):
    return [c for c in remote.paths() if not c.startswith("GET ")]


def test_local_mode_approval_is_listed_and_nothing_is_sent(db, session, remote, monkeypatch):
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": [{"kind": "user", "id": "user_1"}]})]
    remote.routes[MINE] = [(200, {"docs": []})]
    remote.routes["GET /analysis-docs?session=another&scope_kind=user&scope_id=user_1"] = [(200, {"docs": []})]
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    p = plans.propose(db, boss, "# Cache plan\n\n## Summary\n\nShorten the TTL.", plan_id=waiting_draft(db))
    repo = p["visual"]["repo_root"]
    up = ad.AnalysisDocs(repo, identity=lambda: "a" * 40, start_thread=False)
    monkeypatch.setitem(ad._instances, repo, up)

    path = "/v1/analysis-docs"
    code, body = _get(path, AUTH, "drafts=true")
    assert code == 200
    assert [(d["doc_id"], d["draft"]) for d in body["docs"]] == [
        (p["id"], {"repo": repo, "session": boss.id, "phase": "draft"})]
    assert _get(path, AUTH, "drafts=true&session=another")[1]["docs"] == []
    assert _get(path, AUTH)[1]["docs"] == []

    saved = {"doc_id": "shared", "source": {"kind": "goal", "ref": p["id"], "session": boss.id}}
    remote.routes[MINE] = [(200, {"docs": [saved]})]
    assert _get(path, AUTH, "drafts=true")[1]["docs"] == [dict(saved, local_plan_id=p["id"])]
    remote.routes[MINE] = [(200, {"docs": []})]
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, org_id) VALUES (?, ?, ?, ?)",
                  (p["id"], "shared", "user_1", "org_team"))
    # Shared under the team, then signed in to the personal org, with no Library: its author keeps it, from here,
    # with the org to switch back to.
    sign_in(remote, features=(), org="org_personal")
    assert [(d["doc_id"], d["draft"]) for d in _get(path, AUTH, "drafts=true")[1]["docs"]] == [
        (p["id"], {"repo": repo, "session": boss.id, "phase": "draft", "shared": True, "org": "org_team"})]
    sign_in(remote, org="org_other")     # another org's Library reads, but doesn't list the shared doc
    assert [d["draft"].get("org") for d in _get(path, AUTH, "drafts=true")[1]["docs"]] == ["org_team"]
    sign_in(remote, org="org_team")
    # Shared, the plan is no draft: the Library lists it (with the reader's grants a design alone gets,
    # and its reader model's kind) as a design, which the app opens in the author's reader.
    linked_doc = {"doc_id": "shared", "kind": "feature", "can_edit": True, "can_comment": True, "latest_version": None}
    remote.routes[MINE] = [(200, {"docs": [linked_doc]})]
    assert _get(path, AUTH, "drafts=true")[1]["docs"] == [
        dict(linked_doc, kind="design", plan_repo=repo, local_plan_id=p["id"]),
    ]
    with db.tx() as c:
        c.executemany("INSERT INTO plan_versions (plan_id, version, rev, state, asked_by, asked_at, library_rev)"
                      " VALUES (?, ?, ?, ?, 'person', 1, ?)",
                      [(p["id"], 3, p["rev"], "archived", 4), (p["id"], 6, p["rev"], "asking", 5)])
    [listed] = _get(path, AUTH, "drafts=true")[1]["docs"]
    assert listed["latest_version"] is None
    assert listed["local_versions"] == [{"version": 6, "rev": p["rev"]}, {"version": 3, "rev": p["rev"]}]
    remote.routes["GET /analysis-docs/shared"] = [(200, {"doc_id": "shared", "design": {"rev": 5}})]
    code, detail = _get(f"{path}/shared", AUTH)
    assert code == 200
    assert detail["local_versions"] == listed["local_versions"]
    team = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    # A malformed sibling must not prevent the team plan's approval history from loading.
    remote.routes[team] = [(200, {"docs": [{}, dict(linked_doc, latest_version=8)]})]
    [listed] = _get(path, AUTH, "drafts=true&scope=team:team_1")[1]["docs"]
    assert listed["latest_version"] == 8
    assert [v["version"] for v in listed["local_versions"]] == [6, 3]
    remote.routes[MINE] = [(200, {"docs": [linked_doc]})]
    with db.tx() as c:
        c.execute("UPDATE plan_shares SET owner='other' WHERE plan_id=?", (p["id"],))
    assert _get(path, AUTH, "drafts=true")[1]["docs"] == [dict(linked_doc, kind="design")]
    remote.routes[MINE] = [(200, {"docs": []})]
    with db.tx() as c:
        c.execute("DELETE FROM plan_versions WHERE plan_id=?", (p["id"],))
        c.execute("DELETE FROM plan_shares WHERE plan_id=?", (p["id"],))
        c.execute("UPDATE plans SET state='approved' WHERE id=?", (p["id"],))
    plans._to_library(p, {}, [], None, {})
    assert _get(path, AUTH, "drafts=true")[1]["docs"] == []
    assert bus.tail(db, kinds=("library.plan_filed",)) == []
    assert up.flush()

    code, body = _get(path, AUTH, "drafts=true")
    assert code == 200 and [d["title"] for d in body["docs"]] == ["Cache plan"]
    assert body["docs"][0]["plan_repo"] == repo
    [event] = bus.tail(db, kinds=("library.plan_filed",))
    assert (event["repo_root"], event["root_id"]) == (repo, boss.id)
    code, doc = _get(f"/v1/analysis-docs/{body['docs'][0]['doc_id']}", AUTH)
    assert code == 200 and "Shorten the TTL." in doc["files"][0]["md"]
    assert sent(remote) == []       # nothing uploaded


@pytest.mark.variant("A rate-limited listing must not turn a shared plan into a local draft before or after caching")
@pytest.mark.parametrize("refused, status", [
    ((429, {"error": "rate_limited"}), 429),
    pytest.param((403, {"error": "key_unavailable"}), 503, id="key-unavailable",
                 marks=pytest.mark.variant("an unavailable org key comes back as 403 but is temporary")),
    pytest.param((403, {}), 502, id="firewall",
                 marks=pytest.mark.variant("a firewall 403 with no Library error code is temporary")),
])
def test_listing_refused_for_now_keeps_the_shared_plan_listed_never_a_draft(db, session, remote, refused, status):
    """F-library-rules-6: the person's Library reads, refused for a while (429), turned their shared plans into
    Drafts from this Mac. And every listing read the scopes again, which spent those reads."""
    remote.switches = {"store": "on"}       # the Library on the servers
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": [{"kind": "user", "id": "user_1"},
                                                                      {"kind": "org", "id": "org_1"}]})]
    remote.routes[MINE] = [(200, {"docs": []})]
    org = "GET /analysis-docs?scope_kind=org&scope_id=org_1"
    shared_doc = {"doc_id": "shared", "kind": "feature", "can_edit": True, "can_comment": True}
    remote.routes[org] = [refused, (200, {"docs": [shared_doc]}), refused]
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    p = plans.propose(db, boss, "# Index cleanup\n\n## Summary\n\nDrop the old index.", plan_id=waiting_draft(db))
    with db.tx() as c:
        c.execute("INSERT INTO plan_shares (plan_id, doc_id, owner, org_id) VALUES (?, ?, ?, ?)",
                  (p["id"], "shared", "user_1", "org_1"))
    path = "/v1/analysis-docs"

    # Refused with no list kept: an error, not the shared plan as this Mac's Draft.
    assert _get(path, AUTH, "drafts=true")[0] == status
    code, body = _get(path, AUTH, "drafts=true")
    assert code == 200 and [d["doc_id"] for d in body["docs"]] == ["shared"]
    # Refused again: the last list.
    code, again = _get(path, AUTH, "drafts=true")
    assert code == 200 and again == body
    assert remote.paths().count("GET /analysis-docs/scopes") == 1


@pytest.mark.variant("A transient user failure must not mask a simultaneous team denial and replay cached docs")
def test_listing_mixed_denial_evicts_cached_team_docs(remote):
    remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED})]
    team = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    shared = (200, {"docs": [{"doc_id": "team-doc"}]})
    unavailable = (503, {"error": "unavailable"})
    remote.routes[MINE] = [(200, {"docs": []}), (429, {"error": "rate_limited"}), unavailable, unavailable]
    remote.routes[team] = [shared, unavailable, (403, {"error": "forbidden"}), unavailable]
    path = "/v1/analysis-docs"

    code, body = _get(path, AUTH)
    assert code == 200 and [d["doc_id"] for d in body["docs"]] == ["team-doc"]
    assert _get(path, AUTH) == (200, body)  # Only transient failures.
    assert _get(path, AUTH)[0] == 403
    assert _get(path, AUTH)[0] >= 500  # Going offline cannot restore the denied list.

    # Even when the aggregate succeeds, its denied scope loses its own fallback.
    remote.routes[MINE] = [(200, {"docs": []}), unavailable]
    remote.routes[team] = [shared, (403, {"error": "forbidden"}), unavailable, unavailable]
    assert _get(path, AUTH, "scope=team:team_1")[1]["docs"] == body["docs"]
    assert _get(path, AUTH)[1]["docs"] == []
    assert _get(path, AUTH, "scope=team:team_1")[0] >= 500
    assert _get(path, AUTH)[1]["docs"] == []


@pytest.mark.variant("a known refused team leaves the personal and aggregate fallbacks usable during rate limiting")
def test_repeated_scope_refusal_preserves_other_library_fallbacks(remote):
    path, team = "/v1/analysis-docs", "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    mine = {"docs": [{"doc_id": "personal"}]}
    busy = (429, {"error": "rate_limited"})
    forbidden = (403, {"error": "forbidden"})
    remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED})]
    remote.routes[MINE] = [(200, mine)]
    remote.routes[team] = [forbidden]

    assert _get(path, AUTH) == (200, mine)
    assert _get(path, AUTH, "scope=user") == (200, mine)
    assert _get(path, AUTH, "scope=team:team_1")[0] == 403
    remote.routes[MINE] = [busy]
    assert _get(path, AUTH) == (200, mine)
    assert _get(path, AUTH, "scope=user") == (200, mine)

    filtered_query = "scope=team:team_1&session=shared-session"
    filtered_team = "GET /analysis-docs?session=shared-session&scope_kind=group&scope_id=team_1"
    team_docs = {"docs": [{"doc_id": "team"}]}
    remote.routes[filtered_team] = [(200, team_docs)]
    assert _get(path, AUTH, filtered_query) == (200, team_docs)
    assert _get(path, AUTH, "scope=team:team_1")[0] == 403
    remote.routes[filtered_team] = [busy]
    assert _get(path, AUTH, filtered_query)[0] == 429
    assert _get(path, AUTH)[0] == 429


@pytest.mark.variant("a warm request pin can run out of time before license.current checks the entitlement")
def test_busy_warm_library_pin_is_temporary(remote, monkeypatch):
    holder = warm_token.WarmToken(credentials.default_store(), remote)
    monkeypatch.setattr(auth, "_warm", holder)

    def sign_in_busy():
        raise warm_token.SignInRefreshing()

    monkeypatch.setattr(holder, "_held", sign_in_busy)
    with credentials.reading(), pytest.raises(ad.SignInBusy):
        ad.require_entitlement()


@pytest.mark.variant("switching before the warm pin returns must not pair its new credentials with the old marker")
def test_org_switch_during_warm_pin(remote, monkeypatch):
    holder = warm_token.WarmToken(credentials.default_store(), remote)
    monkeypatch.setattr(auth, "_warm", holder)
    pin = auth.warm_pin

    def switch():
        with auth.refresh_lock():
            auth._invalidate_signin()
            sign_in(remote, org="org_B", plan="team")

    def pin_after_switch(store):
        other = threading.Thread(target=switch)
        other.start()
        other.join()
        return pin(store)

    monkeypatch.setattr(auth, "warm_pin", pin_after_switch)
    with credentials.reading(), pytest.raises(auth.AuthError) as e:
        credentials.request_store(pin=True)
    assert e.value.code == "record_changed"


@pytest.mark.parametrize("mode", [
    pytest.param("cold", marks=pytest.mark.variant("a cold read switched after its scopes is refused before the fan-out")),
    pytest.param("warm", marks=pytest.mark.variant("the warm daemon store must reject a replaced sign-in")),
    pytest.param("cold-401", marks=pytest.mark.variant("a 401 must not replay the listing with another org's bearer")),
    pytest.param("cold-expiring", marks=pytest.mark.variant("a preflight refresh must not adopt another org's bearer")),
    pytest.param("late-refusal", marks=pytest.mark.variant("a delayed refusal from the old org must preserve the new org's list")),
])
def test_org_switch_during_read(remote, monkeypatch, mode):
    """A listing whose sign-in changes while it reads is refused as account_changed (503): answered for
    neither org, and nothing of it kept."""
    monkeypatch.setattr(library_listings, "time", SimpleNamespace(monotonic=lambda: 1000.0, time=time.time))
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now)
    sign_in(remote, org="org_A", plan="team")
    store = credentials.default_store()
    token_a = store.load()["access_token"]
    if mode == "warm":
        monkeypatch.setattr(auth, "_warm", warm_token.WarmToken(store, remote))
    path = "/v1/analysis-docs"
    scopes = "GET /analysis-docs/scopes"
    mine = {"kind": "user", "id": "user_1"}
    busy = (429, {"error": "rate_limited"})
    remote.switches = {"store": "on"}
    warmed = []

    def switch(org):
        with auth.refresh_lock():
            auth._invalidate_signin()
            sign_in(remote, org=org, plan="team")

    def read_scopes(form, headers):
        nonlocal now
        # The switch is another request, outside this request's pinned credentials.
        other = threading.Thread(target=switch, args=("org_B",))
        other.start()
        other.join()
        if mode == "cold-expiring":
            now += 870
        return 200, {"scopes": [mine]}

    def warm_new_org():
        switch("org_B")
        warmed.append(_get(path, AUTH))

    listed = []     # the org of each bearer the personal listing was asked with

    def list_mine(form, headers):
        org = "A" if headers["Authorization"] == f"Bearer {token_a}" else "B"
        listed.append(org)
        if mode == "late-refusal" and org == "A":
            other = threading.Thread(target=warm_new_org)
            other.start()
            other.join()
            return 403, {"error": "forbidden"}
        if mode == "cold-401" and org == "A":
            # Switched while A's listing is in flight; then A's bearer is refused.
            other = threading.Thread(target=switch, args=("org_B",))
            other.start()
            other.join()
            return 401, {"error": "invalid_token"}
        return 200, {"docs": [{"doc_id": f"doc-of-org-{org}"}]}

    plain_scopes = [(200, {"scopes": [mine]})]
    remote.routes[scopes] = plain_scopes if mode in ("late-refusal", "cold-401") else read_scopes
    remote.routes[MINE] = list_mine
    response = _get(path, AUTH)
    assert response[0] == 503 and response[1]["error"]["code"] == "account_changed"
    if mode == "cold-401":
        assert listed == ["A"]          # asked once, with A's bearer; never replayed with B's
    elif mode == "late-refusal":
        assert listed == ["A", "B"]
        assert warmed == [(200, {"docs": [{"doc_id": "doc-of-org-B"}]})]
        remote.routes[MINE] = [busy]
        assert _get(path, AUTH) == warmed[0]
        return
    else:
        assert listed == []             # switched at the scope stage: no listing for either org
    switch("org_A")
    remote.routes[scopes] = remote.routes[MINE] = [busy]
    assert _get(path, AUTH)[0] == 429


@pytest.mark.parametrize("refusal", [
    pytest.param("listing", marks=pytest.mark.variant("a scoped list refusal clears topic and aggregate fallbacks")),
    pytest.param("detail", marks=pytest.mark.variant("opening a refused document invalidates the listing cache")),
    pytest.param("detail-401-busy", marks=pytest.mark.variant("a failed token refresh must not hide the first 401")),
    pytest.param("detail-401-twice", marks=pytest.mark.variant("a listing kept between one read's two 401s")),
    pytest.param("warm-detail-401-busy", marks=pytest.mark.variant("a warm token's second response can hide the first 401")),
    pytest.param("topics", marks=pytest.mark.variant("topic refusals must also clear kept listings")),
    pytest.param("signed-out", marks=pytest.mark.variant("an upstream 401 is translated to a daemon 402")),
    pytest.param("fanout", marks=pytest.mark.variant("a refused team is skipped when the personal scope answers")),
    pytest.param("fanout-401", marks=pytest.mark.variant("the team answers before the personal scope's sign-in is refused")),
    pytest.param("in-flight", marks=pytest.mark.variant("a detail refusal invalidates an older listing still in flight")),
    pytest.param("expired", marks=pytest.mark.variant("access loss during an outage has no refusal to clear the cache")),
    pytest.param("map", marks=pytest.mark.variant("a team's refusal met outside a listing (the map) must clear its lists")),
])
def test_removed_member_does_not_get_kept_team_content(remote, monkeypatch, refusal):
    now = 1000.0
    monkeypatch.setattr(library_listings, "time", SimpleNamespace(monotonic=lambda: now, time=time.time))
    path, query = "/v1/analysis-docs", "scope=team:team_1"
    team_docs = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    team_topics = "GET /analysis-docs/topics?scope_kind=group&scope_id=team_1"
    scopes = "GET /analysis-docs/scopes"
    doc = {"doc_id": "team-secret", "topics": ["secret"]}
    topics = {"topics": [{"topic": "secret", "count": 1}]}
    forbidden = (403, {"error": "forbidden"})
    remote.switches = {"store": "on"}
    remote.routes[scopes] = [(200, {"scopes": SHARED})]
    remote.routes[MINE] = [(200, {"docs": []})]
    remote.routes[team_docs] = [(200, {"docs": [doc]})]
    remote.routes[team_topics] = [(200, topics)]

    assert _get(path, AUTH) == (200, {"docs": [doc]})
    assert _get(path, AUTH, query) == (200, {"docs": [doc]})
    assert _get(f"{path}/topics", AUTH, query) == (200, topics)
    if refusal == "listing":
        remote.routes[team_docs] = [forbidden]
        assert _get(path, AUTH, query)[0] == 403
    elif refusal == "detail":
        remote.routes["GET /analysis-docs/team-secret"] = [forbidden]
        assert _get(f"{path}/team-secret", AUTH)[0] == 403
        # Listed again since: the same refusal is new to that listing.
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
        assert _get(f"{path}/team-secret", AUTH)[0] == 403
    elif refusal == "detail-401-busy":
        remote.routes["GET /analysis-docs/team-secret"] = [(401, {"error": "invalid_token"})]
        remote.routes["POST /token/refresh"] = [(503, {"error": "unavailable"})]
        assert _get(f"{path}/team-secret", AUTH)[0] == 502
        # Listed again since: the same document's next 401 is a new refusal.
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
        assert _get(f"{path}/team-secret", AUTH)[0] == 502
    elif refusal == "detail-401-twice":
        remote.routes["POST /token/refresh"] = lambda form, headers: (200, remote.issue())
        remote.routes["GET /entitlement"] = [(200, {"entitlement": sign(
            remote.key, claims(features=["analysis_docs"]))})]
        refused, listed = [], []

        def refused_twice(form, headers):
            refused.append(headers["Authorization"])
            if len(refused) == 2:       # another request lists the team before the second refusal
                other = threading.Thread(target=lambda: listed.append(_get(path, AUTH, query)))
                other.start()
                other.join()
            return 401, {"error": "invalid_token"}

        remote.routes["GET /analysis-docs/team-secret"] = refused_twice
        assert _get(f"{path}/team-secret", AUTH)[0] == 402
        assert len(set(refused)) == 2 and listed == [(200, {"docs": [doc]})]
    elif refusal == "warm-detail-401-busy":
        holder = warm_token.WarmToken(credentials.default_store(), remote)
        monkeypatch.setattr(auth, "_warm", holder)
        pair = remote.issue()

        def detail_after_rotation(form, headers):
            if headers["Authorization"] == f"Bearer {pair['access_token']}":
                return 429, {"error": "rate_limited"}
            # The warm holder gets a replacement token while the first request is in flight.
            with auth.refresh_lock():
                holder.view.save({**holder.view.load(), "access_token": pair["access_token"],
                                  "refresh_token": pair["refresh_token"], "access_expires_at": time.time() + 900})
            return 401, {"error": "invalid_token"}

        remote.routes["GET /analysis-docs/team-secret"] = detail_after_rotation
        assert _get(f"{path}/team-secret", AUTH)[0] == 429
    elif refusal == "topics":
        remote.routes[team_topics] = [(404, {"error": "not_found"})]
        assert _get(f"{path}/topics", AUTH, query)[0] == 404
        # The team's listing answered since, by another address of the same scope.
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
        assert _get(f"{path}/topics", AUTH, query)[0] == 404
    elif refusal == "signed-out":
        def rotated_elsewhere(form, headers):
            # Another process can rotate this sign-in without changing its generation.
            with auth.refresh_lock():
                store = credentials.default_store()
                pair = remote.issue()
                store.save({**store.load(), "access_token": pair["access_token"],
                            "refresh_token": pair["refresh_token"], "access_expires_at": time.time() + 900})

            def list_with_rotated_bearer(form, headers):
                if headers["Authorization"] == f"Bearer {pair['access_token']}":
                    return 200, {"docs": [doc]}
                return 401, {"error": "invalid_token"}

            remote.routes[team_docs] = list_with_rotated_bearer
            return 401, {"error": "invalid_token"}

        remote.routes[team_docs] = rotated_elsewhere
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
        assert "POST /token/refresh" not in remote.paths()
        remote.routes["POST /token/refresh"] = lambda form, headers: (200, remote.issue())
        remote.routes["GET /entitlement"] = [(200, {"entitlement": sign(
            remote.key, claims(features=["analysis_docs"]))})]
        remote.routes[team_docs] = [(401, {"error": "invalid_token"})]
        assert _get(path, AUTH, query)[0] == 402
    elif refusal == "fanout":
        remote.routes[team_docs] = [forbidden]
        assert _get(path, AUTH) == (200, {"docs": []})
    elif refusal == "fanout-401":
        answered = threading.Event()

        def team_first(form, headers):
            answered.set()
            return 200, {"docs": [doc]}

        def then_refused(form, headers):
            assert answered.wait(5)
            return 401, {"error": "invalid_token"}

        remote.routes[team_docs] = team_first
        remote.routes[MINE] = then_refused
        remote.routes["POST /token/refresh"] = lambda form, headers: (200, remote.issue())
        remote.routes["GET /entitlement"] = [(200, {"entitlement": sign(
            remote.key, claims(features=["analysis_docs"]))})]
        assert _get(path, AUTH) == (200, {"docs": [doc]})
    elif refusal == "in-flight":
        remote.routes["GET /analysis-docs/team-secret"] = [forbidden]

        def read_before_removal(form, headers):
            refusals = []
            other = threading.Thread(target=lambda: refusals.append(_get(f"{path}/team-secret", AUTH)[0]))
            other.start()
            other.join()
            assert refusals == [403]
            return 200, {"docs": [doc]}

        remote.routes[team_docs] = read_before_removal
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
    elif refusal == "map":
        remote.routes[team_docs] = [forbidden]
        assert _get(f"{path}/map", AUTH, urlencode({"scope_kind": "group", "scope_id": "team_1"}))[0] == 403
    else:
        now += 60
        remote.routes[team_docs] = [(503, {"error": "unavailable"})]
        assert _get(path, AUTH, query) == (200, {"docs": [doc]})
        now += 240

    remote.routes[MINE] = remote.routes[team_docs] = remote.routes[team_topics] = [(429, {"error": "rate_limited"})]
    assert _get(path, AUTH, query)[0] == 429
    assert _get(f"{path}/topics", AUTH, query)[0] == 429
    if refusal == "fanout":
        assert _get(path, AUTH) == (200, {"docs": []})
    else:
        assert _get(path, AUTH)[0] == 429


@pytest.mark.variant("a scopes refresh omitting a team evicts its fallbacks even while a combined read is running")
@pytest.mark.parametrize("read", [
    "all-topics",
    pytest.param("all-docs", marks=pytest.mark.variant("late combined listings preserve a retained copy of a duplicate")),
    pytest.param("team-docs", marks=pytest.mark.variant("a late team listing must refuse the removed team")),
    pytest.param("team-topics", marks=pytest.mark.variant("a late team topic response must refuse the removed team")),
])
def test_removed_member_noticed_by_scopes_only(remote, read):
    path = "/v1/analysis-docs"
    topics_path = f"{path}/topics"
    scopes = "GET /analysis-docs/scopes"
    removed = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    removed_topics = "GET /analysis-docs/topics?scope_kind=group&scope_id=team_1"
    retained = "GET /analysis-docs?scope_kind=group&scope_id=team_2"
    remaining = [SHARED[0], {"kind": "group", "id": "team_2"}]
    doc = {"doc_id": "team-secret", "topics": ["secret", "shared"]}
    other_doc = {"doc_id": "still-shared", "topics": ["shared"]}
    duplicate = {"doc_id": other_doc["doc_id"], "topics": ["secret"]}
    own_doc = {"doc_id": "mine", "topics": ["personal"]}
    team_docs = {"docs": [doc, duplicate]}
    team_topics = {"topics": [{"topic": "secret", "count": 2}, {"topic": "shared", "count": 1}]}
    remote.switches = {"store": "on"}
    remote.routes[scopes] = [(200, {"scopes": [*SHARED, remaining[1]]})]
    remote.routes[MINE] = [(200, {"docs": [own_doc]})]
    remote.routes[removed] = [(200, team_docs)]
    remote.routes[removed_topics] = [(200, team_topics)]
    remote.routes[retained] = [(200, {"docs": [other_doc]})]

    assert _get(path, AUTH) == (200, {"docs": [own_doc, doc, duplicate]})
    assert _get(topics_path, AUTH) == (200, {"topics": [team_topics["topics"][0],
                                                       {"topic": "personal", "count": 1}, team_topics["topics"][1]]})
    assert _get(path, AUTH, "scope=team:team_1") == (200, team_docs)
    assert _get(topics_path, AUTH, "scope=team:team_1") == (200, team_topics)
    assert _get(path, AUTH, "scope=team:team_2") == (200, {"docs": [other_doc]})

    def read_before_removal(form, headers):
        remote.routes[scopes] = [(200, {"scopes": remaining})]
        routes_actions.forget_docs_scopes()
        observed = []
        other = threading.Thread(target=lambda: observed.append(_get(f"{path}/scopes", AUTH)))
        other.start()
        other.join()
        assert observed == [(200, {"scopes": remaining})]
        return 200, team_topics if read == "team-topics" else team_docs

    remote.routes[removed_topics if read == "team-topics" else removed] = read_before_removal
    endpoint = topics_path if read.endswith("topics") else path
    if read.startswith("team-"):
        status, body = _get(endpoint, AUTH, "scope=team:team_1")
        assert status == 403 and body["error"]["code"] == "forbidden"
    elif read == "all-docs":
        assert _get(endpoint, AUTH) == (200, {"docs": [own_doc, other_doc]})
    else:
        assert _get(endpoint, AUTH) == (200, {"topics": [{"topic": "personal", "count": 1},
                                                          {"topic": "shared", "count": 1}]})
    busy = [(429, {"error": "rate_limited"})]
    for route in (MINE, removed, removed_topics, retained):
        remote.routes[route] = busy
    for listing, query in [(path, "scope=team:team_1"), (topics_path, "scope=team:team_1"),
                           (path, ""), (topics_path, "")]:
        assert _get(listing, AUTH, query)[0] == 429
    assert _get(path, AUTH, "scope=team:team_2") == (200, {"docs": [other_doc]})


@pytest.mark.variant("a team with no list of its own, omitted by a scopes read the daemon's own scope cache never saw")
@pytest.mark.parametrize("read", ["kept", pytest.param("in-flight", marks=pytest.mark.variant(
    "a combined read in flight must not answer or keep the omitted team's docs"))])
def test_combined_listing_alone_forgets_an_omitted_team(remote, read):
    path, scopes = "/v1/analysis-docs", "GET /analysis-docs/scopes"
    team = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    own_doc, doc = {"doc_id": "mine"}, {"doc_id": "team-secret"}
    remote.switches = {"store": "on"}
    remote.routes[scopes] = [(200, {"scopes": SHARED})]
    remote.routes[MINE] = [(200, {"docs": [own_doc]})]
    remote.routes[team] = [(200, {"docs": [doc]})]

    def omit_team():
        remote.routes[scopes] = [(200, {"scopes": SHARED[:1]})]
        ad.api("GET", "/analysis-docs/scopes")      # as a brief's read of the scopes does

    if read == "kept":
        assert _get(path, AUTH) == (200, {"docs": [own_doc, doc]})
        omit_team()
    else:
        def omitted_meanwhile(form, headers):
            other = threading.Thread(target=omit_team)
            other.start()
            other.join()
            return 200, {"docs": [doc]}

        remote.routes[team] = omitted_meanwhile
        assert _get(path, AUTH) == (200, {"docs": [own_doc]})
    remote.routes[MINE] = remote.routes[team] = [(429, {"error": "rate_limited"})]
    assert _get(path, AUTH)[0] == 429


@pytest.mark.variant("a combined read forgotten by a refusal naming no scope still learns of a later leave")
def test_forgotten_combined_read_drops_a_team_left_afterwards(remote):
    path, scopes = "/v1/analysis-docs", "GET /analysis-docs/scopes"
    team = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    own_doc = {"doc_id": "mine"}
    remote.switches = {"store": "on"}
    remote.routes[scopes] = [(200, {"scopes": SHARED})]
    remote.routes[MINE] = [(200, {"docs": [own_doc]})]
    remote.routes["GET /analysis-docs/gone"] = [(403, {"error": "forbidden"})]

    def refused_then_left(form, headers):
        def act():
            assert _get(f"{path}/gone", AUTH)[0] == 403
            remote.routes[scopes] = [(200, {"scopes": SHARED[:1]})]
            routes_actions.forget_docs_scopes()
            assert _get(f"{path}/scopes", AUTH)[0] == 200

        other = threading.Thread(target=act)
        other.start()
        other.join()
        return 200, {"docs": [{"doc_id": "team-secret"}]}

    remote.routes[team] = refused_then_left
    assert _get(path, AUTH) == (200, {"docs": [own_doc]})


@pytest.mark.parametrize("action", [
    "switch-org",
    pytest.param("logout", marks=pytest.mark.variant("sign-out must discard both caches even after signing back in")),
])
def test_library_reads_are_forgotten_on_account_change(remote, monkeypatch, action):
    path, scopes = "/v1/analysis-docs", "GET /analysis-docs/scopes"
    remote.switches = {"store": "on"}
    remote.routes[scopes] = [(200, {"scopes": [{"kind": "user", "id": "user_1"}]})]
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "old"}]})]
    assert _get(path, AUTH)[0] == 200

    if action == "switch-org":
        monkeypatch.setattr(auth, "_signed_in_providers", lambda: ())
        monkeypatch.setattr(model_availability, "reportable_models", lambda names: None)
        remote.routes["GET /orgs"] = [(200, {"orgs": []})]
        for org in ("org_2", "org_1"):
            remote.routes[f"GET /entitlement?org_id={org}"] = [(200, {
                "entitlement": sign(remote.key, claims(org_id=org, features=["analysis_docs"]))})]
            assert _send("POST", "/v1/account/switch-org", {"org": org})[0] == 200
    else:
        assert _send("POST", "/v1/account/logout")[0] == 200
        sign_in(remote)

    remote.routes[scopes] = remote.routes[MINE] = [(429, {"error": "rate_limited"})]
    assert _get(f"{path}/scopes", AUTH)[0] == 429
    assert _get(path, AUTH)[0] == 429


@pytest.mark.variant("a new sign-in generation can retain the same account and org without a daemon hook")
def test_library_scopes_are_refetched_after_sign_in_in_another_process(remote):
    path = "/v1/analysis-docs/scopes"
    team_docs, team_query = "GET /analysis-docs?scope_kind=group&scope_id=team_1", "scope=team:team_1"
    remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED})]
    remote.routes[team_docs] = [(200, {"docs": [{"doc_id": "team-doc"}]})]
    assert _get(path, AUTH) == (200, {"scopes": SHARED})
    assert _get("/v1/analysis-docs", AUTH, team_query)[0] == 200

    # A CLI sign-in replaces the credentials and marker without running the daemon's hooks.
    with auth.refresh_lock():
        sign_in(remote)
        auth._write_marker()
    # A list kept under the previous sign-in is not answered for this one.
    remote.routes[team_docs] = [(429, {"error": "rate_limited"})]
    assert _get("/v1/analysis-docs", AUTH, team_query)[0] == 429
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED[:1]})]
    assert _get(path, AUTH) == (200, {"scopes": SHARED[:1]})


@pytest.mark.parametrize("storage", [
    pytest.param("server", marks=pytest.mark.variant("a listing whose warm pin overlaps a switch must not pin and answer the new account")),
    pytest.param("local", marks=pytest.mark.variant("the refusal must not be absorbed into the docs the new account keeps on this Mac")),
])
def test_listing_switched_during_its_warm_pin_is_refused(remote, monkeypatch, storage):
    sign_in(remote, org="org_A", plan="team")
    monkeypatch.setattr(auth, "_warm", warm_token.WarmToken(credentials.default_store(), remote))
    pin, switched = auth.warm_pin, []

    def switch_to_b():
        auth._invalidate_signin()
        sign_in(remote, org="org_B", plan="team")
        if storage == "local":      # what B keeps on this Mac
            local_library.add([{"name": "plan.md", "md": "# B's"}], {}, identity="b" * 40)

    def pin_after_switch(store):
        if not switched:        # the first pin of the request: another request switches meanwhile
            switched.append(True)
            other = threading.Thread(target=switch_to_b)
            with auth.refresh_lock():
                other.start()
                other.join()
        return pin(store)

    monkeypatch.setattr(auth, "warm_pin", pin_after_switch)
    if storage == "server":
        remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED[:1]})]
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "doc-of-org-B"}]})]
    code, body = _get("/v1/analysis-docs", AUTH)
    assert (code, body["error"]["code"]) == (503, "account_changed")
    assert MINE not in remote.paths()


@pytest.mark.variant("a cold switch met by the entitlement check is a replacement, not a sign-out")
def test_listing_switched_during_its_entitlement_check_is_refused(remote, monkeypatch):
    from brindle.pro import analysis_docs

    require, switched = analysis_docs.require_entitlement, []

    def entitled_after_switch(store=None):
        if not switched:
            switched.append(True)
            other = threading.Thread(target=lambda: (auth._invalidate_signin(), sign_in(remote, org="org_B")))
            with auth.refresh_lock():
                other.start()
                other.join()
        return require(store)

    monkeypatch.setattr(analysis_docs, "require_entitlement", entitled_after_switch)
    remote.switches = {"store": "on"}
    code, body = _get("/v1/analysis-docs", AUTH)
    assert (code, body["error"]["code"]) == (503, "account_changed")
    assert MINE not in remote.paths()


@pytest.mark.parametrize("answer", [
    pytest.param("listed", marks=pytest.mark.variant("a sign-in replaced after the last check must not get the old listing")),
    pytest.param("kept", marks=pytest.mark.variant("a list kept under the new sign-in must not answer an older request")),
])
def test_listing_whose_sign_in_is_replaced_after_its_check_is_refused(remote, monkeypatch, answer):
    remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED[:1]})]
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "of-the-first-sign-in"}]})]
    if answer == "kept":
        assert _get("/v1/analysis-docs", AUTH)[0] == 200
        remote.routes[MINE] = [(429, {"error": "rate_limited"})]
    check, replaced, read = library_listings._ListingIdentity.check, [], remote.paths().count(MINE) + 1

    def replaced_after_check(self):
        check(self)
        # Once the listing was read, its last check: the same account signs in again, is listed and kept.
        if not replaced and remote.paths().count(MINE) == read:
            replaced.append(True)
            with auth.refresh_lock():
                sign_in(remote)
                auth._write_marker()
            if answer == "kept":
                library_listings.forget_listings()
                remote.routes[MINE] = [(200, {"docs": [{"doc_id": "of-the-second"}]})]
                other = threading.Thread(target=lambda: _get("/v1/analysis-docs", AUTH))
                other.start()
                other.join()

    monkeypatch.setattr(library_listings._ListingIdentity, "check", replaced_after_check)
    code, body = _get("/v1/analysis-docs", AUTH)
    assert (code, body["error"]["code"]) == (503, "account_changed")


@pytest.mark.variant("a cold listing's own revoked sign-in is signed out, not a replacement")
def test_listing_whose_sign_in_is_revoked_reads_as_signed_out(remote):
    remote.switches = {"store": "on"}
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED})]
    remote.routes["GET /analysis-docs?scope_kind=group&scope_id=team_1"] = [(401, {"error": "invalid_token"})]
    remote.routes["POST /token/refresh"] = [(400, {"error": "invalid_grant"})]
    code, body = _get("/v1/analysis-docs", AUTH, "scope=team:team_1")
    assert (code, body["error"]["code"]) == (402, "signed_out")


@pytest.mark.variant("regression: with the library on this Mac, a refused server listing must list the docs kept here, not the refusal")
def test_library_on_this_mac_lists_its_kept_docs_while_the_server_is_refused(remote):
    """With the Library on this Mac, a server listing refused for now (here 503) still lists the docs kept here,
    rather than failing or answering with an older list."""
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": [{"kind": "user", "id": "user_1"}]})]
    remote.routes[MINE] = [(503, {"error": "unavailable"})]
    kept = local_library.add([{"name": "plan.md", "md": "# Kept"}], {}, identity="a" * 40)["doc_id"]

    code, body = _get("/v1/analysis-docs", AUTH)
    assert code == 200 and [d["doc_id"] for d in body["docs"]] == [kept]


@pytest.mark.parametrize("unavailable", [
    None,
    pytest.param("settings", marks=pytest.mark.variant("an unread personal opt-out must prevent upload")),
    pytest.param("policy", marks=pytest.mark.variant("an unread org policy must prevent upload even with a remembered team")),
    pytest.param("scopes", marks=pytest.mark.variant("an unread group membership must prevent upload even with a policy")),
    pytest.param("invalid-settings", marks=pytest.mark.variant("a missing switches object is different from an empty one")),
    pytest.param("invalid-scopes", marks=pytest.mark.variant("a missing scopes list is different from an empty one")),
    pytest.param("invalid-store", marks=pytest.mark.variant("an invalid store value cannot stand in for an unset choice")),
    pytest.param("invalid-group", marks=pytest.mark.variant("a group with no id may be subject to a storage lock")),
])
def test_team_plan_upload_requires_available_settings(unavailable, tmp_path, remote):
    sign_in(remote, plan="team", features=("analysis_docs", "analysis_docs_team"))
    remote.switches = {}
    paths = {"settings": "GET /me/analysis-docs/settings", "policy": "GET /orgs/org_1/analysis-docs/policy",
             "scopes": "GET /analysis-docs/scopes"}
    remote.routes[paths["policy"]] = [(200, {"switches": {}, "groups": {
        "team_1": {"switches": {"store": "enforced_off"}},
    }})]
    remote.routes[paths["scopes"]] = [(200, {"scopes": []})]
    malformed = {"invalid-settings": ("settings", {}), "invalid-scopes": ("scopes", {}),
                 "invalid-store": ("settings", {"switches": {"store": "OFF"}}),
                 "invalid-group": ("scopes", {"scopes": [{"kind": "group"}]})}
    if unavailable in malformed:
        endpoint, response = malformed[unavailable]
        remote.routes[paths[endpoint]] = [(200, response)]
    elif unavailable is not None:
        remote.routes[paths[unavailable]] = [(503, {"error": "unavailable"})]
    if unavailable == "policy":
        local_library.remember_group("team_1")
    up = ad.AnalysisDocs(str(tmp_path), identity=lambda: "a" * 40, start_thread=False)
    files = [{"name": "plan.md", "md": "# Plan"}]

    up.submit([ad.Doc(files=files, source={"kind": "goal"}, plan=True)])
    assert up.flush()

    if unavailable is None:
        assert [doc["files"] for doc in remote.uploads] == [files]
        assert local_library.records() == []
    else:
        assert remote.uploads == []
        assert [doc["files"] for doc in local_library.records()] == [files]


def test_another_account_never_lists_or_uploads_the_plans(remote):
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": [{"kind": "user", "id": "user_2"}]})]
    remote.routes["GET /analysis-docs?scope_kind=user&scope_id=user_2"] = [(200, {"docs": []})]
    mine = local_library.add([{"name": "plan.md", "md": "# Mine"}], {}, identity="a" * 40)["doc_id"]

    sign_in(remote, sub="user_2")
    assert _get("/v1/analysis-docs", AUTH)[1]["docs"] == []
    assert _get(f"/v1/analysis-docs/{mine}", AUTH)[0] != 200
    assert local_library.set_location("server")["moved"] == 0 and remote.uploads == []

    sign_in(remote)
    assert [r["doc_id"] for r in local_library.records()] == [mine]


def test_kept_doc_with_server_copy_opens_without_library(remote):
    record = local_library.add([{"name": "plan.md", "md": "# Kept"}], {}, identity="a" * 40)
    doc_id = record["doc_id"]
    server_id = local_library.server_copy(doc_id)
    path = f"GET /analysis-docs/{server_id}"
    remote.routes[path] = [(503, {"error": "unavailable"})]

    status, doc = _get(f"/v1/analysis-docs/{doc_id}", AUTH)

    assert status == 200 and doc["files"] == record["files"]
    assert path not in remote.paths()


def test_kept_doc_read_applies_repo_airgap_policy(remote, tmp_path, monkeypatch):
    monkeypatch.setattr(airgap, "_armed", False)
    monkeypatch.setattr(airgap, "_warned", False)
    repo_config = tmp_path / ".brindle" / "config.json"
    repo_config.parent.mkdir()
    repo_config.write_text('{"airgap": true}')
    kept = local_library.add([{"name": "plan.md", "md": "# Kept"}], {})

    status, _ = _get(f"/v1/analysis-docs/{kept['doc_id']}", AUTH, query=urlencode({"repo": str(tmp_path)}))

    assert status == 402
    assert airgap.enabled()


def test_library_timing_traces_route_and_pro_call_without_document_data(remote, monkeypatch, capsys):
    remote.routes["GET /analysis-docs/private-doc"] = lambda *_: (200, {"files": [{"md": "private text"}]})
    path = "/v1/analysis-docs/private-doc"
    query = "repo=private-repo"

    monkeypatch.delenv("BRINDLE_TIMING", raising=False)
    assert _get(path, AUTH, query)[0] == 200
    assert "brindle-library-timing" not in capsys.readouterr().err

    monkeypatch.setenv("BRINDLE_TIMING", "1")
    assert _get(path, AUTH, query)[0] == 200
    lines = [line for line in capsys.readouterr().err.splitlines() if line.startswith("brindle-library-timing")]
    assert [line.split()[1:3] for line in lines] == [["pro", "doc"], ["daemon", "doc"]]
    assert all("private" not in line and "status=200" in line for line in lines)


@pytest.mark.parametrize("fails", ["delete", pytest.param("write", marks=pytest.mark.variant(
    "a server copy is deleted only once its local write has succeeded"))])
def test_move_to_local_keeps_every_plan(fails, remote, monkeypatch):
    remote.switches = {"store": "on"}
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "d1", "title": "One"}, {"doc_id": "d2", "title": "Two"}]})]
    for d in ("d1", "d2"):
        remote.routes[f"GET /analysis-docs/{d}"] = [(200, {"id": d, "files": [{"name": "plan.md", "md": d}],
                                                           "scopes": SHARED[:1]})]
    remote.routes["DELETE /analysis-docs/d1"] = [(200, {})]
    remote.routes["DELETE /analysis-docs/d2"] = [(500, {"error": "boom"}) if fails == "delete" else (200, {})]
    add = local_library.add

    def flaky_add(files, source, **kw):
        if fails == "write" and kw.get("doc_id") == "d2":
            raise OSError("disk full")
        return add(files, source, **kw)

    monkeypatch.setattr(local_library, "add", flaky_add)

    got = local_library.set_location("local")

    assert (got["moved"], got["left"]) == (1, 1)
    assert local_library.choice() == "local"
    assert local_library.get("d1")["files"] == [{"name": "plan.md", "md": "d1"}]
    if fails == "delete":       # kept here, and on the server too
        assert local_library.get("d2")["files"] == [{"name": "plan.md", "md": "d2"}]
    else:                       # not written here: never deleted there
        assert local_library.get("d2") is None
        assert "DELETE /analysis-docs/d2" not in remote.paths()


def test_round_trip_keeps_one_record_per_plan_and_its_repo(remote):
    """A plan kept here and shared, and a downloaded one, survive repeated
    moves to this Mac as one record each, and go back under their own repo."""
    kept = local_library.add([{"name": "plan.md", "md": "# Kept"}], {}, identity="a" * 40)["doc_id"]
    assert local_library.server_copy(kept) == "uploaded"            # shared: its server copy exists
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "uploaded"}, {"doc_id": "d1"}]})]
    remote.routes["GET /analysis-docs/uploaded"] = [(200, {"id": "uploaded", "files": [], "scopes": SHARED})]
    remote.routes["GET /analysis-docs/d1"] = [(200, {"id": "d1", "files": [{"name": "p.md", "md": "d1"}],
                                                     "repo_key": "rk1", "scopes": SHARED[:1]})]
    remote.routes["DELETE /analysis-docs/d1"] = [(200, {})]

    for _ in range(2):
        local_library.set_location("local")
        assert sorted(r["doc_id"] for r in local_library.records()) == sorted([kept, "d1"])

    remote.uploads.clear()
    assert local_library.set_location("server")["left"] == 0
    assert [u["repo_key"] for u in remote.uploads] == ["rk1"]       # d1 only: kept's shared copy stands
    assert local_library.records() == []


def test_an_archived_library_doc_stays_archived_across_moves(remote):
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "d1", "archived_at": 5}]})]
    remote.routes["GET /analysis-docs/d1"] = [(200, {"id": "d1", "files": [{"name": "p.md", "md": "d1"}],
                                                     "repo_key": "rk1", "scopes": SHARED[:1]})]
    remote.routes["DELETE /analysis-docs/d1"] = [(200, {})]
    local_library.set_location("local")
    assert [d["archived_at"] for d in local_library.listed()] == [5]

    archive = "POST /analysis-docs/uploaded/archive"
    remote.routes[archive] = [(500, {"error": "boom"})]
    remote.routes["GET /analysis-docs/uploaded"] = [(200, {"id": "uploaded", "files": [], "scopes": SHARED[:1]})]
    for _ in range(2):
        assert local_library.set_location("server")["left"] == 1    # not archived there yet: it stays here
    assert len(remote.uploads) == 1
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "uploaded", "archived_at": None}]})]
    remote.routes["DELETE /analysis-docs/uploaded"] = [(200, {})]
    local_library.set_location("local")
    assert [d["archived_at"] for d in local_library.listed()] == [5]
    remote.routes[archive] = [(200, {"id": "uploaded"})]
    assert local_library.set_location("server")["left"] == 0 and local_library.records() == []


@pytest.mark.parametrize("status", [503, pytest.param(404, marks=pytest.mark.variant(
    "a server copy that is gone is uploaded again rather than assumed"))])
def test_move_to_servers_keeps_a_plan_whose_server_copy_is_unconfirmed(status, remote):
    kept = local_library.add([{"name": "plan.md", "md": "# Kept"}], {}, identity="a" * 40)["doc_id"]
    local_library.server_copy(kept)
    remote.uploads.clear()
    remote.routes["GET /analysis-docs/uploaded"] = [(status, {"error": "unavailable"})]

    got = local_library.set_location("server")

    if status == 503:           # not confirmed: the local copy stays, counted as left
        assert (got["left"], len(remote.uploads)) == (1, 0) and local_library.get(kept) is not None
    else:                       # gone: uploaded again before the local copy goes
        assert (got["left"], len(remote.uploads)) == (0, 1) and local_library.get(kept) is None


@pytest.mark.parametrize("level", [pytest.param("team", marks=pytest.mark.variant(
    "a team's enforced store beats the person's saved choice, learned by the daemon's own read")),
                                   pytest.param("org", marks=pytest.mark.variant(
    "an Enterprise org's own enforced value applies when its team's switches are empty"))])
def test_enforced_location_beats_the_persons_choice(level, db, tmp_path, remote):
    from brindle.daemon import routes_actions
    from brindle.pro import library_folders

    sign_in(remote, features=("analysis_docs", "analysis_docs_team", "analysis_docs_enterprise"))
    enforced = {"store": "enforced_on"}
    remote.routes["GET /orgs/org_1/analysis-docs/policy"] = [(200, {
        "switches": enforced if level == "org" else {}, "groups": {"team_1": {"switches": enforced if level == "team" else {}}}})]
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED})]
    local_library.remember("local")

    assert routes_actions.library_on_this_mac() is False        # the daemon's own read learns the team
    state = next(s for s in ad.switch_states() if s["name"] == "store")
    assert state["locked"] and state["on"]                       # shown as locked on, not the person's choice
    with pytest.raises(ad.Locked):
        local_library.set_location("local")
    assert sent(remote) == []
    library_folders.remember_repo(db, "user", "user_1", "repo-designs", str(tmp_path))
    remote.routes["GET /analysis-folders?scope_kind=user&scope_id=user_1"] = [(200, {"folders": [
        {"id": "account-designs", "name": "Designs"}, {"id": "repo-designs", "name": "Designs"},
    ]})]
    placement = {}

    def place(form, _headers):
        placement.update(form["folder"])
        return 200, {"folder": placement}

    remote.routes["PUT /analysis-docs/uploaded/design/folder"] = place
    up = ad.AnalysisDocs(str(tmp_path), identity=lambda: "a" * 40, start_thread=False)
    up.submit([ad.Doc(files=[{"name": "plan.md", "md": "# Plan"}], source={"kind": "goal"}, plan=True)])
    assert up.flush()
    assert len(remote.uploads) == 1 and local_library.records() == []  # stored on the servers
    assert placement == {"scope": {"kind": "user", "id": "user_1"}, "id": "repo-designs"}
    [event] = bus.tail(db, kinds=("library.plan_filed",))
    assert event["repo_root"] == str(tmp_path)


@pytest.mark.parametrize("admin,lock", [(None, None), pytest.param("share", "enforced_off", marks=pytest.mark.variant(
    "a sub-switch the admin locks off stays off when the library moves to the servers")),
    ("share", "enforced_on")])
@pytest.mark.variant("each starting switch state must end on after the move")
def test_location_carries_the_switches_that_need_the_servers(admin, lock, remote):
    remote.routes[MINE] = lambda f, h: (200, {"docs": []})
    if lock == "enforced_off":
        sign_in(remote, features=("analysis_docs", "analysis_docs_team", "analysis_docs_enterprise"))
        remote.routes["GET /orgs/org_1/analysis-docs/policy"] = lambda f, h: (
            200, {"switches": {admin: lock}, "groups": {}})
        remote.routes["GET /analysis-docs/scopes"] = lambda f, h: (200, {"scopes": SHARED[:1]})
    if lock == "enforced_on":                           # a Team admin's lock on the person's team
        sign_in(remote, features=("analysis_docs", "analysis_docs_team"), plan="team")
        remote.routes["GET /orgs/org_1/analysis-docs/policy"] = lambda f, h: (
            200, {"switches": {}, "groups": {"team_1": {"switches": {admin: lock}}}})
        remote.routes["GET /analysis-docs/scopes"] = lambda f, h: (200, {"scopes": SHARED})
        # Left off by an earlier move to this Mac: the Library weighs a lock only where it reaches, so
        # an "off" of the person's own would still refuse a share where it doesn't.
        remote.switches = {"store": "off", admin: "off"}

    def states(body):
        return {s["name"]: s for s in body["switches"]}

    for on in (True, False):
        code, body = _send("PUT", "/v1/analysis-docs/switches", {"name": "store", "on": on})
        assert code == 200, body
        got = states(body)
        assert got["store"]["on"] is on
        for name in ("share", "assist", "prompt_analysis", "import_upload"):
            assert got[name]["on"] is (lock == "enforced_on" if name == admin else on), name
        if admin:
            assert got[admin]["locked"] and got[admin]["org"] == lock
        if lock == "enforced_off":
            assert admin not in remote.switches          # the locked switch is left alone, never set
        elif lock == "enforced_on":
            assert remote.switches[admin] == "on"        # set with the move to the servers, kept by the move back


@pytest.mark.variant("A listing refused for now with no account must answer as a service error, not escape as the private carrier")
def test_kept_listing_without_an_entitlement_still_translates_a_refusal_for_now(monkeypatch):
    """No account to keep a last list under: a listing refused for now answers as the service error it is,
    never the private carrier _for_now raised it as."""
    from types import SimpleNamespace

    from brindle.daemon import routes_actions, routes_read
    from brindle.service.errors import ServiceError

    def not_entitled(repo, store=None):
        raise ServiceError("not_entitled", "no plan", 402)

    def server_down():
        raise routes_read._RefusedForNow(ServiceError("unavailable", "down", 503))

    monkeypatch.setattr(routes_actions, "_docs_entitlement", not_entitled)
    with pytest.raises(ServiceError) as refused:
        routes_read._kept_listing(SimpleNamespace(query_params={}), ("", ()), server_down)
    assert refused.value.code == "unavailable"


def test_listing_identity_switch_during_scope_fetch_cannot_fill_the_old_cache(remote, monkeypatch):
    from types import SimpleNamespace

    from brindle.daemon import routes_actions, routes_read
    from brindle.service.errors import ServiceError

    def switch_account(form, headers):
        sign_in(remote, sub="user_2")
        return 200, {"scopes": SHARED}

    path = "GET /analysis-docs/scopes"
    remote.routes[path] = switch_account
    with credentials.reading(), pytest.raises(ServiceError):
        routes_actions.docs_scopes()
    sign_in(remote)
    remote.routes[path] = [(200, {"scopes": []})]
    assert routes_actions.docs_scopes() == []

    # A scoped listing already has a usable fallback for A. Neither a fresh
    # response nor that fallback may answer the request after the switch.
    docs = "/v1/analysis-docs"
    query = "scope=team:team_1"
    path = "GET /analysis-docs?scope_kind=group&scope_id=team_1"
    saved = {"doc_id": "saved"}
    remote.routes[path] = [(200, {"docs": [saved]})]
    assert _get(docs, AUTH, query)[1]["docs"] == [saved]
    for result in [(200, {"docs": [{"doc_id": "in-flight"}]}), (503, {})]:
        def switch_during_listing(form, headers):
            sign_in(remote, sub="user_2")
            return result

        remote.routes[path] = switch_during_listing
        assert _get(docs, AUTH, query)[0] >= 400
        sign_in(remote)
    remote.routes[path] = [(503, {})]
    assert _get(docs, AUTH, query)[1]["docs"] == [saved]

    # Switch after discovery, then back before the outer listing checks its owner.
    routes_actions.forget_docs_scopes()
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED[1:]})]
    discover = routes_actions.docs_scopes

    def discover_then_switch(repo):
        scopes = discover(repo)
        sign_in(remote, sub="user_2")
        return scopes

    def read_all_scopes():
        try:
            return routes_actions.docs_everywhere("/analysis-docs", None, {})
        finally:
            sign_in(remote)

    monkeypatch.setattr(routes_actions, "docs_scopes", discover_then_switch)
    remote.routes[path] = [(200, {"docs": [{"doc_id": "other"}]})]
    calls = remote.paths().count(path)
    request = SimpleNamespace(query_params={})
    with pytest.raises(ServiceError):
        routes_read._kept_listing(request, ("all",), read_all_scopes)
    assert remote.paths().count(path) == calls

    def offline():
        raise ServiceError("unavailable", "offline", 503)

    with pytest.raises(ServiceError):
        routes_read._kept_listing(request, ("all",), offline)


def test_picker_account_never_lists_another_accounts_library(db, session, remote):
    """The chat's Library picker names the account it is drawn for: once the daemon is signed in as someone
    else in the same org, it gets a refusal, never that person's docs or this Mac's drafts."""
    path = "/v1/analysis-docs"
    pin = "expected_org=org_1&expected_sub=user_1"
    boss, _ = session
    visual_offers.person_spoke(db, boss, "Make a planning doc.")
    plans.propose(db, boss, "# Index cleanup\n\n## Summary\n\nDrop the old index.", plan_id=waiting_draft(db))
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": SHARED[:1]})]
    remote.routes[MINE] = [(200, {"docs": [{"doc_id": "mine"}]})]
    code, body = _get(path, AUTH, pin)
    assert code == 200 and [d["doc_id"] for d in body["docs"]] == ["mine"]

    sign_in(remote, sub="user_2")
    private = (200, {"docs": [{"doc_id": "private"}]})
    remote.routes["GET /analysis-docs/scopes"] = [(200, {"scopes": [{"kind": "user", "id": "user_2"}]})]
    remote.routes["GET /analysis-docs?scope_kind=user&scope_id=user_2"] = [private]
    remote.routes["GET /analysis-docs?scope_kind=group&scope_id=team_1"] = [private]
    before = remote.paths()
    for query in ("", "&scope=user", "&scope=team:team_1", "&drafts=true"):
        code, body = _get(path, AUTH, pin + query)
        assert (code, body["error"]["code"]) == (409, "account_changed"), query
    assert remote.paths() == before         # refused before anything was asked of the Library

    # No Library for the account signed in now: it can't be checked, so this Mac's drafts don't stand in.
    sign_in(remote, sub="user_2", features=())
    assert _get(path, AUTH, "drafts=true")[0] == 200
    assert _get(path, AUTH, pin + "&drafts=true")[0] >= 400
    assert _get(path, AUTH, "expected_org=org_1")[0] == 400     # half a pair pins nothing


@pytest.mark.parametrize("cause", [
    pytest.param("denial", marks=pytest.mark.variant(
        "A direct team denial must invalidate a separate aggregate's cached and in-flight results")),
    pytest.param("scope", marks=pytest.mark.variant("Scope discovery can remove a team without a listing denial")),
    "discovery-denial",
])
def test_listing_revocation_blocks_aggregate_fallback(remote, cause):
    from contextvars import Context
    from types import SimpleNamespace

    from brindle.daemon import routes_actions, routes_read
    from brindle.service.errors import ServiceError

    scopes = "GET /analysis-docs/scopes"
    remote.routes[scopes] = [(200, {"scopes": SHARED}), (200, {"scopes": SHARED[:1]})]
    assert routes_actions.docs_scopes() == SHARED

    def aggregate(fetch):
        return routes_read._kept_listing(SimpleNamespace(query_params={}), ("", (), False), fetch)

    def offline():
        if cause == "discovery-denial":
            return routes_actions.docs_everywhere("/analysis-docs", None, {})
        raise ServiceError("unavailable", "offline", 503)

    def pending():
        if cause == "discovery-denial":
            routes_actions.forget_docs_scopes()
            remote.routes[scopes] = [(403, {"error": "forbidden"}), (503, {"error": "unavailable"})]
            assert _get("/v1/analysis-docs/scopes", AUTH)[0] == 403
        elif cause == "scope":
            routes_actions.forget_docs_scopes()
            assert Context().run(routes_actions.docs_scopes) == SHARED[:1]
        else:
            remote.routes["GET /analysis-docs?scope_kind=group&scope_id=team_1"] = [(403, {"error": "forbidden"})]
            assert _get("/v1/analysis-docs", AUTH, "scope=team:team_1")[0] == 403
        with pytest.raises(ServiceError) as refused:
            aggregate(offline)
        assert refused.value.http_status >= 500
        return ["old"]

    assert aggregate(lambda: ["saved"]) == ["saved"]
    with pytest.raises(ServiceError) as stale:
        aggregate(pending)
    assert stale.value.http_status == 403
    with pytest.raises(ServiceError):
        aggregate(offline)


@pytest.mark.variant("A team refusal must invalidate both the saved group alias and an older success still in flight, even across a sign-in switch")
def test_listing_revocation_invalidates_pending_and_cached_team_results(remote):
    from types import SimpleNamespace

    from brindle.daemon import routes_read
    from brindle.service.errors import ServiceError

    def read(fetch, scope="group:team_1"):
        return routes_read._kept_listing(SimpleNamespace(query_params={}), (scope, ()), fetch)

    def denied():
        if switch:
            sign_in(remote, sub="user_2")
        raise ServiceError("forbidden", "revoked", 403)

    def unavailable():
        raise ServiceError("unavailable", "offline", 503)

    def pending():
        # A second request finishes while this older success is still in flight.
        with pytest.raises(ServiceError) as refused:
            read(denied, "team:team_1")
        if switch:
            assert refused.value.code == "account_changed"
            sign_in(remote)
        else:
            assert refused.value.http_status == 403
        with pytest.raises(ServiceError) as offline:
            read(unavailable)
        assert offline.value.http_status == 503
        return ["old"]

    for switch in (False, True):
        assert read(lambda: ["saved"]) == ["saved"]
        with pytest.raises(ServiceError) as stale:
            read(pending)
        assert stale.value.http_status == 403
        with pytest.raises(ServiceError) as offline:
            read(unavailable)
        assert offline.value.http_status == 503
        assert read(lambda: ["fresh"]) == ["fresh"]
        assert read(unavailable) == ["fresh"]
