"""After joining a team, brindle switches to it on its own only when that's safe
(brindle.pro.team_seat): at sign-in, at ``org join``, when the app's org list
refresh finds a new team, and from a ``brindle://org/<id>`` link."""
import io
import json

import pytest
from starlette.requests import Request

from brindle.pro import account, auth, credentials, license, team_seat
from pro_fixtures import BASE, backend, claims, pro_env, sign, signing_key  # noqa: F401 - fixtures
from test_pro_team import login

TEAM = "org_team1"
OTHER = "org_team2"
PERSONAL = "org_1"           # the personal org of pro_fixtures' entitlements


def org(org_id, personal=False, plan="team"):
    return {"org_id": org_id, "name": org_id, "personal": personal, "role": "member", "plan": plan}


@pytest.fixture
def seat(backend, monkeypatch):
    """A signed-in account on its free personal org; ``seat.orgs`` is what GET /orgs lists."""
    backend.plan = "free"
    backend.store = credentials.default_store()
    backend.orgs = [org(PERSONAL, personal=True, plan="free")]
    backend.running = False

    def guarded(fn):
        def route(form, headers):
            return fn(form, headers) if backend._bearer(headers) else (401, {"error": "invalid_token"})
        return route

    backend.routes["GET /orgs"] = guarded(lambda f, h: (200, {"orgs": list(backend.orgs)}))
    for team in (TEAM, OTHER):
        backend.routes[f"GET /entitlement?org_id={team}"] = guarded(
            lambda f, h, team=team: (200, {"entitlement": sign(backend.key, claims(
                org_id=team, plan="team", features=["team"], role="member"))}))
    backend.routes[f"GET /entitlement?org_id={PERSONAL}"] = guarded(
        lambda f, h: (200, {"entitlement": sign(backend.key, claims(plan=backend.plan))}))

    def accept(form, headers):
        backend.orgs.append(org(TEAM))
        return 200, {"org_id": TEAM, "role": "member"}

    backend.routes["POST /invites/accept"] = guarded(accept)
    login(backend, claims(plan="free"), signin="a")

    def approved(client, store, **kw):     # a sign-in always lands on the personal org
        login(backend, claims(plan=backend.plan))
        return license.verify(store.load()["entitlement"], issuer=BASE)

    monkeypatch.setattr(auth, "login", approved)
    # The daemon's account read builds its own ProAccount: same backend, same fake sessions.
    monkeypatch.setattr(account.ProAccount, "_client", lambda self, base: auth.Client(BASE, transport=backend))
    monkeypatch.setattr(team_seat, "sessions_running", lambda: backend.running)
    return backend


def run(backend, *args):
    out = io.StringIO()
    code = account.ProAccount("/repo", store=backend.store, transport=backend, out=out,
                              sessions_running=lambda: backend.running).run(list(args))
    assert code == 0, out.getvalue()
    return out.getvalue()


def working_org(backend):
    return backend.store.load().get("org_id")


def app_account():
    from brindle.daemon import routes_read

    routes_read._account_details.cache_clear()
    request = Request({"type": "http", "method": "GET", "path": "/v1/account", "query_string": b"",
                       "headers": []})
    return json.loads(routes_read.account(request).body)


def held_open(monkeypatch, *names):
    """Files ``names`` open elsewhere without sharing delete (a virus scanner, say), as Windows
    treats them: replacing or removing one is refused."""
    import os

    from brindle import private_file

    replace, safe_replace, unlink = os.replace, private_file.replace, os.unlink

    def refused(path):
        if os.path.basename(path) in names:
            raise PermissionError(13, "The process cannot access the file", os.fspath(path))

    monkeypatch.setattr(os, "replace", lambda src, dst, **kw: refused(dst) or replace(src, dst, **kw))
    monkeypatch.setattr(private_file, "replace", lambda src, dst: refused(dst) or safe_replace(src, dst))
    monkeypatch.setattr(os, "unlink", lambda path, **kw: refused(path) or unlink(path, **kw))


def sign_in(backend):
    """`brindle account login` (its browser or device flow faked in ``seat``)."""
    return run(backend, "login")


@pytest.mark.variant("sign-in is its own entry point: a missing call there leaves a new member on personal")
def test_joined_team_seat_switches_at_sign_in(seat):
    seat.orgs.append(org(TEAM))
    sign_in(seat)
    assert working_org(seat) == TEAM
    assert license.current(refresh=False, store=seat.store).org_id == TEAM


def test_joined_team_seat_switches_at_join(seat):
    run(seat, "org", "join", "invite-code")
    assert working_org(seat) == TEAM


@pytest.mark.variant("refresh is its own entry point: a team joined on the web must switch without a sign-in")
def test_joined_team_seat_switches_on_refresh_when_a_new_team_appears(seat):
    first = app_account()                    # the first look only records the teams there are
    assert first["org_id"] == PERSONAL and first["team_offer"] == []
    seat.orgs.append(org(TEAM))              # joined on the web meanwhile
    listed = seat.routes["GET /orgs"]
    # Once switched, the org list can't be had: the answer still follows the switch.
    seat.routes["GET /orgs"] = lambda f, h: (503, {"error": "unavailable"}) if working_org(seat) else listed(f, h)
    got = app_account()
    assert working_org(seat) == TEAM
    assert (got["org_id"], got["plan"]) == (TEAM, "team")
    assert [o["id"] for o in got["orgs"] if o["current"]] == [TEAM]


def test_joined_team_seat_refresh_offers_a_team_it_already_knew_until_left_and_rejoined(seat):
    seat.orgs.append(org(TEAM))
    assert app_account()["team_offer"] == [TEAM]     # a team they've long had: offered, not switched
    assert working_org(seat) is None
    seat.orgs.remove(org(TEAM))                      # left it ...
    app_account()
    seat.orgs.append(org(TEAM))                      # ... and joined it again: new again
    app_account()
    assert working_org(seat) == TEAM


def test_joined_team_seat_a_sign_in_replaced_after_the_org_list_is_left_alone(seat):
    """Another account signs in after A's org list was read: A's list is neither acted on nor kept for B."""
    from brindle.pro._files import private_dir

    listed = seat.routes["GET /orgs"]

    def then_b_signs_in(form, headers):
        answer = listed(form, headers)
        seat.routes["GET /orgs"] = listed
        login(seat, claims(plan="free", sub="user_2"), signin="b")
        return answer

    seat.routes["GET /orgs"] = then_b_signs_in
    run(seat, "org", "join", "invite-code")
    assert working_org(seat) is None
    assert "user_2" not in team_seat._read(private_dir() / team_seat.FILE)


@pytest.mark.parametrize("route, when", [
    pytest.param("refresh", "orgs", marks=pytest.mark.variant("the refresh route has its own read; the link row does not cover it")),  # B signs in while A's org list is on its way
    ("link", "orgs"),
    # ... and the entitlement cache on disk can't be invalidated: Windows refuses to replace or
    # remove a file while anyone has it open without sharing delete (a virus scanner, say).
    ("refresh", "orgs-cache-held"),
    ("refresh", "liveness-idle"),   # ... while sessions are checked: the switch is refused under the lock
    ("link", "liveness-busy"),      # ... while sessions are checked, and one is running
    ("refresh", "sign-out"),        # A signs out while the org list is on its way
])
def test_joined_team_seat_daemon_drops_an_org_list_read_for_a_replaced_sign_in(seat, monkeypatch, route, when):
    """Neither daemon reply answers from what was read for A once the store holds another sign-in."""
    from brindle.daemon import routes_actions
    from brindle.service.errors import ServiceError

    app_account()
    seat.orgs.append(org(TEAM))

    def b_signs_in():
        login(seat, claims(plan="free", sub="user_2"), signin="b")
        seat.orgs.remove(org(TEAM))             # B isn't in A's team

    if when in ("orgs", "orgs-cache-held", "sign-out"):
        listed = seat.routes["GET /orgs"]

        def then(form, headers):
            answer = listed(form, headers)      # A's list, with A's team
            seat.routes["GET /orgs"] = listed
            b_signs_in() if when != "sign-out" else seat.store.delete()
            if when == "orgs-cache-held":
                held_open(monkeypatch, license.DISK_CACHE_GEN, license.DISK_CACHE_FILE)
            return answer

        seat.routes["GET /orgs"] = then
    else:
        def checking_sessions():
            monkeypatch.setattr(team_seat, "sessions_running", lambda: False)
            b_signs_in()
            return when == "liveness-busy"

        monkeypatch.setattr(team_seat, "sessions_running", checking_sessions)
    if when == "sign-out":
        assert app_account() == {"signed_in": False, "name": None, "email": None, "plan": None,
                                 "orgs": [], "team_offer": []}
        return
    if route == "refresh":
        got = app_account()
        assert got["subject"] == "user_2"
        assert TEAM not in [o["id"] for o in got["orgs"]] and got["team_offer"] == []
    else:
        with pytest.raises(ServiceError):
            routes_actions.account_org_link(None, {}, {"org": TEAM})
    assert working_org(seat) is None


@pytest.mark.variant("race: a paid personal plan saved after the decision must still block the switch")
def test_joined_team_seat_a_personal_plan_paid_while_deciding_stays(seat, monkeypatch):
    """A refresh saves a paid personal entitlement after the decision, before the switch."""
    app_account()
    seat.orgs.append(org(TEAM))

    def paid_meanwhile():                              # the last check before the switch
        cur = seat.store.load()
        seat.store.save({**cur, "entitlement": sign(seat.key, claims(plan="pro"))})
        return False

    monkeypatch.setattr(team_seat, "sessions_running", paid_meanwhile)
    app_account()
    assert working_org(seat) is None


@pytest.mark.variant("race: an explicit personal choice saved after the decision must still win")
def test_joined_team_seat_explicit_choice_made_while_deciding_wins(seat, monkeypatch):
    """`org use personal` lands after the refresh decided to switch, before it switched."""
    app_account()
    seat.orgs.append(org(TEAM))

    def chooses_personal_now():                        # the last check before the switch
        run(seat, "org", "use", "personal")
        return False

    monkeypatch.setattr(team_seat, "sessions_running", chooses_personal_now)
    app_account()
    assert working_org(seat) is None


def _chose_personal(backend):
    backend.orgs.append(org(TEAM))
    run(backend, "org", "use", TEAM)
    run(backend, "org", "use", "personal")
    backend.orgs.remove(org(TEAM))


@pytest.mark.variant("each row is a separate safety condition; dropping any one check switches a seat unsafely")
@pytest.mark.parametrize("unsafe", [
    _chose_personal,
    lambda b: b.orgs.append(org(OTHER)),                                       # a second team
    lambda b: setattr(b, "running", True),                                     # a session is running
    lambda b: (setattr(b, "plan", "pro"), login(b, claims(plan="pro"))),       # paid personal plan
], ids=["explicit-personal", "two-teams", "sessions-running", "paid-personal"])
def test_joined_team_seat_stays_put_when_unsafe(seat, unsafe):
    unsafe(seat)
    out = run(seat, "org", "join", "invite-code")
    assert working_org(seat) is None
    assert f"org use {TEAM}" in out           # the step to switch, printed instead


def test_joined_team_seat_explicit_personal_choice_persists(seat):
    seat.orgs.append(org(TEAM))
    sign_in(seat)
    assert working_org(seat) == TEAM
    run(seat, "org", "use", PERSONAL)         # the app's picker names the personal org by its id
    sign_in(seat)                             # signing in again lands on personal ...
    assert working_org(seat) is None          # ... and stays there
    assert app_account()["team_offer"] == [TEAM]   # switching by hand is still offered
    run(seat, "org", "use", TEAM)             # a later pick of the team doesn't undo the choice
    sign_in(seat)
    assert working_org(seat) is None


@pytest.mark.parametrize("member", [True, False])
def test_joined_team_seat_org_link(seat, member):
    from brindle.daemon import routes_actions

    if member:
        seat.orgs.append(org(TEAM))
    got = routes_actions.account_org_link(None, {}, {"org": TEAM})
    assert got == {"member": member, "current": member, "switched": member, "offer": []}
    assert working_org(seat) == (TEAM if member else None)
