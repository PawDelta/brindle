"""A plan share the Library refuses tells the owner the way out (plans.gate's
``unconfirmed``): a refusal of access offers edit reviewers, and when the
Library has no document for the share (404 not_found), the owner can stop
sharing and build."""

import json

import pytest

from brindle import bus, plan_docs, plans, visual_offers
from brindle.approval_sources import PERSON_IN_APP
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs as sd
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixture
from test_plans import DECISIONS, asked, session  # noqa: F401 - fixture
from test_shared_plan_docs import BASE, DESIGN, TEAM, parts, sent, share_asked  # noqa: F401 - fixture


def _owner_shares(db, pid, net, monkeypatch, backend, status, error):
    """The owner shares the plan, then reading its document is refused with
    ``status``: only a read of the document itself says what access is left."""
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    monkeypatch.setattr(ad, "on_merged", lambda *a: None)
    monkeypatch.setattr(sd, "account", lambda store=None: "user_1")   # the account that shared it
    share_asked(db, pid, TEAM, reviewers=[{"sub": "u_a", "required": True}], **net)
    backend.routes[f"GET {DESIGN}"] = lambda form, headers: (status, {"error": error})
    with pytest.raises(RuntimeError):
        sd.sync(db, pid)


@pytest.mark.variant("a Library access refusal must not let the owner stop sharing around the required review")
def test_a_share_the_library_refuses_offers_the_owner_a_way_out(db, parts, backend, monkeypatch):
    pid, lib, net = parts
    _owner_shares(db, pid, net, monkeypatch, backend, 403, "forbidden")
    unconfirmed = plans.gate(db, plans.get(db, pid))["unconfirmed"]
    assert unconfirmed["reason"] == plans.ACCESS_REFUSED
    assert unconfirmed["can_stop_sharing"] is False   # a refusal never opens a way around the review
    assert unconfirmed["can_edit_reviewers"] is True


FIREWALL_PAGE = {"text": "<html><head><title>403 Forbidden</title></head></html>", "content_type": "text/html"}


def _firewall(passing):
    """pawdelta.com's firewall: its own 403 page, before the Library reads the
    request (no Library error code), for any body holding HTML or SVG markup."""
    return lambda form, headers: (403, FIREWALL_PAGE) if "<" in json.dumps(form) else passing(form, headers)


@pytest.mark.parametrize("refusing", ["POST /analysis-docs", f"POST {BASE}/share"])
def test_a_share_the_firewall_refuses_says_so(db, session, parts, backend, refusing):
    """The share of a plan the firewall refuses names the firewall and the
    request's size, not "HTTP 403", and the daemon doesn't pass it on as a 403,
    which the app reads as the Library refusing the person's account."""
    from brindle.daemon import routes_visuals

    boss, _ = session
    pid, _, net = parts
    visual_offers.person_spoke(db, boss, "Make the planning doc a mockup.")
    plans.propose(db, boss, "# Mockups", [{**DECISIONS[0], "section": "screen"}], plan_id=pid,
                  sections=[{"id": "screen", "title": "The screen", "kind": "svg", "markdown": "<svg><rect/></svg>"}])
    passing = backend.routes[refusing]
    backend.routes[refusing] = _firewall(passing) if refusing == "POST /analysis-docs" else lambda *_: (403, FIREWALL_PAGE)
    with pytest.raises(ServiceError) as e:
        routes_visuals._library(db, pid, lambda s: s.share(db, pid, TEAM, reviewers=[{"sub": "u_d", "required": False}],
                                                            **net))
    assert e.value.http_status == 502 and "firewall" in e.value.message
    if refusing == "POST /analysis-docs":
        create = sent(backend, "POST /analysis-docs")[-1]
        assert f"{-(-len(json.dumps(create, separators=(',', ':')).encode()) // 1024)} KB" in e.value.message
        assert sd.link(db, pid) is None        # nothing was created: the claim is given up, a later share starts afresh


def test_firewall_refusals_after_sharing_name_the_firewall(db, parts, backend, monkeypatch):
    """The owner's edit adds a mockup and the firewall refuses the revision: the
    open reader is told once, and the gate names the firewall. A newer revision
    without it lands, and the owner's comment holding markup is the firewall's
    refusal too, not lost access."""
    pid, _, net = parts
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
    sd.share(db, pid, TEAM, **net)
    sd.sync(db, pid, **net)
    plan_docs.edit(db, pid, 1, "summary", 0, "Workers", "<svg><rect/></svg>")
    route = f"POST {DESIGN}/revisions"
    passing = backend.routes[route]
    backend.routes[route] = _firewall(passing)
    before = bus.tail(db)[-1]["id"]
    sd.sync_open(db, **net)
    [event] = bus.tail(db, before, kinds=("visual.plan_changed",))
    sd.sync_open(db, **net)
    assert not bus.tail(db, event["id"], kinds=("visual.plan_changed",))    # a held revision says nothing new
    assert len(sent(backend, route)) == 1
    asked(db, pid)                          # out for approval as version 1: a draft has no gate
    assert plans.FIREWALL_REFUSED in plans.gate(db, plans.get(db, pid))["unconfirmed"]["message"]

    plans.start_draft(db, pid, author=plan_docs.PERSON)                 # r3: version 1 is frozen
    plan_docs.edit(db, pid, 3, "summary", 0, "<svg><rect/></svg>", "Hosts")
    comments = f"POST {DESIGN}/comments"
    backend.routes[comments] = _firewall(backend.routes[comments])
    tid = plan_docs.comment(db, pid, 4, {"kind": "section", "section": "summary"}, "Like <b>this</b>?")
    assert sd.sync(db, pid, **net)["pushed"] is True
    refused, = sd.author_delivery(db, pid)
    assert (refused["body"]["thread_item"], refused["state"], refused["code"]) == (tid, "refused", ad.FIREWALL)


def test_a_share_the_library_has_no_document_for_can_be_stopped_and_approved(db, parts, backend, monkeypatch):
    pid, _, net = parts
    _owner_shares(db, pid, net, monkeypatch, backend, 404, "not_found")
    unconfirmed = plans.gate(db, plans.get(db, pid))["unconfirmed"]
    assert unconfirmed["can_stop_sharing"] is True
    with pytest.raises(ServiceError):   # the Library has nothing to edit: the error says so
        sd.set_reviewers(db, pid, [{"sub": "u_a", "required": True}], **net)
    sd.stop_sharing(db, pid, 1)
    assert plans.gate(db, plans.get(db, pid)) is None
    plans.decide(db, pid, 1, True, approval=PERSON_IN_APP, then_build=True)
    assert plans.get(db, pid)["state"] == "approved"
