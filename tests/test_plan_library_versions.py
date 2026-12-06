"""A shared plan's versions against the Library's plan-versions contracts (pawdelta-web
docs/design/plan-versions-server.md): a new draft on a version out for sign-off opens the
Library's draft with POST /design/draft and keeps the version's sign-offs, an older Library
without that route falls back to its reopen, and a sign-off the Library refuses as
``not_a_version`` brings the newer version in and is refused as stale."""

import pytest

from brindle import plan_docs, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.pro import analysis_docs as ad
from brindle.pro import shared_docs as sd
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import session  # noqa: F401 - fixture
from test_shared_plan_docs import DESIGN, TEAM, Library, parts, sent  # noqa: F401 - fixture


class VersionedLibrary(Library):
    """The fake Library with frozen versions kept for good. ``newer``: the server with plan
    versions (POST /design/draft, ``versions`` in its design view, sign-offs only on the latest
    version); otherwise one from before them (POST /design/draft is 405, no ``versions``)."""

    def __init__(self, remote, *, newer):
        super().__init__(remote)
        self.newer, self.versions, self.freeze_on_sign_off = newer, [], False
        remote.routes.update({
            f"POST {DESIGN}/draft": self.new_draft if newer else (lambda f, h: (405, {"detail": "Method Not Allowed"})),
            f"POST {DESIGN}/reopen": self.withdraw, f"POST {DESIGN}/sign-offs": self.sign_off,
            f"POST {DESIGN}/freeze": self.freeze_route,
        })

    def freeze(self):
        super().freeze()
        for v in self.versions:
            if v["state"] != "withdrawn":
                v["state"] = "archived"
        self.versions.append({"rev": self.rev, "state": "asking"})

    def latest(self):
        return next((v for v in reversed(self.versions) if v["state"] != "withdrawn"), None)

    def view(self):
        out = super().view()
        if self.newer:
            out["versions"] = [{"version": n, "rev": v["rev"], "frozen_at": 1, "by": "user_1", "state": v["state"]}
                               for n, v in enumerate(self.versions, 1)]
            out["latest_version"] = next((n for n, v in reversed(list(enumerate(self.versions, 1)))
                                          if v["state"] != "withdrawn"), None)
        return out

    def freeze_route(self, form, headers):
        if self.frozen is not None or form["rev"] != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        self.freeze()
        return 200, self.view()

    def new_draft(self, form, headers):
        """As the newer server: a new draft on the version out for sign-off, which keeps it."""
        if form["rev"] != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        self.frozen = None
        return 200, self.view()

    def withdraw(self, form, headers):
        """A reopen: the version and its sign-offs are withdrawn."""
        if self.frozen != form["rev"]:
            return 409, {"error": "stale", "rev": self.rev}
        self.frozen = None
        self.versions[-1]["state"] = "withdrawn"
        self.sign_offs = [s for s in self.sign_offs if s["rev"] != form["rev"]]
        return 200, self.view()

    def sign_off(self, form, headers):
        if self.freeze_on_sign_off:         # the author froze a newer version just before this arrived
            self.freeze_on_sign_off = False
            self.draft.insert("summary", 0, "Agreed: ")
            self.freeze()
        if self.newer and self.draft is not None and (self.latest() or {}).get("rev") != form["rev"]:
            return 409, {"error": "not_a_version"}
        return super().sign_off(form, headers)


def asking(db, pid, lib, net, reviewers):
    """Share the plan, let the Library open its live draft and freeze it: version 1, out for
    sign-off at Library rev 2."""
    sd.share(db, pid, TEAM, reviewers=reviewers, **net)
    lib.open_draft()
    sd.sync(db, pid, **net)
    lib.freeze()
    sd.sync(db, pid, **net)
    assert [(v["version"], v["library_rev"]) for v in db.plan_versions(pid)] == [(1, 2)]


@pytest.fixture
def library(db, parts, backend, monkeypatch):  # noqa: F811 - backend is the fixture
    def make(newer):
        pid, _, net = parts
        monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (net["client"], net["store"]))
        return pid, VersionedLibrary(backend, newer=newer), net
    return make


def test_a_new_draft_on_a_version_out_for_sign_off_keeps_the_version_and_its_sign_offs(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    lib.sign_offs.append({"rev": 2, "sub": "u_a", "at": 9.0})
    sd.sync(db, pid, **net)
    assert plans.gate(db, plans.get(db, pid))["state"] == "ready"

    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    assert sent(backend, f"POST {DESIGN}/draft") == [{"rev": 2}] and not sent(backend, f"POST {DESIGN}/reopen")
    assert lib.frozen is None and plans.phase(db, pid) == "draft"
    sd.sync(db, pid, **net)

    # The draft is discarded: version 1 is the plan again, still asking, and u_a's sign-off still counts.
    plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    sd.sync(db, pid, **net)
    assert [(v["version"], v["state"], v["library_rev"]) for v in db.plan_versions(pid)] == [(1, "asking", 2)]
    assert plans.gate(db, plans.get(db, pid))["state"] == "ready"


def test_an_older_library_without_the_draft_route_reopens_the_version_as_before(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=False)
    asking(db, pid, lib, net, [])

    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    assert sent(backend, f"POST {DESIGN}/draft") == [{"rev": 2}]
    assert sent(backend, f"POST {DESIGN}/reopen") == [{"rev": 2}]
    assert lib.frozen is None and plans.phase(db, pid) == "draft"

    # The next version is asked and a draft started on it: the Library is known not to have the
    # route, so it is reopened straight away.
    sd.sync(db, pid, **net)
    plans.ask_for_approval(db, pid, plans.get(db, pid)["rev"], approval=PERSON_IN_APP)
    assert [(v["version"], v["library_rev"]) for v in db.plan_versions(pid)][-1] == (2, 3)
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    assert len(sent(backend, f"POST {DESIGN}/draft")) == 1
    assert sent(backend, f"POST {DESIGN}/reopen") == [{"rev": 2}, {"rev": 3}]


@pytest.mark.parametrize("there", [
    "new_draft",    # a new draft started on it elsewhere: the Library still lists it asking, so it stays here
    pytest.param("withdrawn", marks=pytest.mark.variant("the versions list's withdrawn row must still take a version back")),  # reopened elsewhere: listed withdrawn, so it is taken back here
])
def test_the_librarys_versions_say_whether_a_version_seen_unfrozen_was_withdrawn(db, library, there):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [])
    if there == "new_draft":
        lib.new_draft({"rev": 2}, {})
    else:
        lib.withdraw({"rev": 2}, {})
    sd.sync(db, pid, **net)
    assert [(v["version"], v["state"]) for v in db.plan_versions(pid)] == ([(1, "asking")] if there == "new_draft"
                                                                            else [])


def test_a_sign_off_on_a_version_the_library_has_replaced_brings_the_newer_one_in_as_stale(db, library):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "user_1"}])
    lib.freeze_on_sign_off = True

    with pytest.raises(ServiceError) as refused:
        sd.sign_off(db, pid, plans.get(db, pid)["rev"], **net)
    assert refused.value.code == "stale"
    assert refused.value.extra["rev"] == plans.get(db, pid)["rev"]
    # The sync it made brought the newer version in: version 2 at Library rev 3.
    assert [(v["version"], v["library_rev"]) for v in db.plan_versions(pid)] == [(1, 2), (2, 3)]
    assert lib.sign_offs == []
