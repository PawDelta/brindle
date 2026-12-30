"""A shared plan's versions against the Library's plan-versions contracts (pawdelta-web
docs/design/plan-versions-server.md): a new draft on a version out for sign-off opens the
Library's draft with POST /design/draft and keeps the version's sign-offs, an older Library
without that route falls back to its reopen, and a sign-off the Library refuses as
``not_a_version`` brings the newer version in and is refused as stale."""

import functools

import pytest

from brindle import plan_docs, plan_outbox, plans
from brindle.approval_sources import PERSON_IN_APP
from brindle.plan_drafts import DraftReplica
from brindle.pro import analysis_docs as ad
from brindle.pro import live_docs
from brindle.pro import shared_docs as sd
from brindle.pro import shared_reader
from brindle.service.errors import ServiceError
from pro_fixtures import backend, pro_env, signing_key  # noqa: F401 - fixtures
from test_plans import session  # noqa: F401 - fixture
from test_shared_plan_docs import DESIGN, DOC, TEAM, Library, parts, sent  # noqa: F401 - fixture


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
            **{f"DELETE {DESIGN}/draft?rev={n}": (functools.partial(self.discard, n) if newer else
                                                  (lambda f, h: (405, {"detail": "Method Not Allowed"})))
               for n in range(1, 12)},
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

    def discard(self, rev, form, headers):
        """As the newer server: the live draft goes back to the latest version's text and state,
        its sign-offs intact; with no draft open after a version, nothing changes."""
        latest = self.latest()
        if latest is None:
            return 409, {"error": "no_version"}
        if rev != self.rev:
            return 409, {"error": "stale", "rev": self.rev}
        if self.frozen is None:
            self.open_draft()
            self.frozen = latest["rev"]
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
    version = DraftReplica.open(db, DOC).sections()
    plan_docs.edit(db, pid, plans.get(db, pid)["rev"], "summary", 0, "", "Abandoned. ")    # no relay: unsent
    assert live_docs.unsent(db, DOC)

    # The draft is discarded at the Library first, while it is still the draft here: its live draft
    # is back at version 1, sign-offs and all.
    key, seen = f"DELETE {DESIGN}/draft?rev=2", []
    backend.routes[key] = lambda f, h, discard=backend.routes[key]: (seen.append(plans.phase(db, pid)), discard(f, h))[1]
    assert plans.discard_draft(db, pid, approval=PERSON_IN_APP)["library_draft_kept"] is False
    assert seen == ["draft"] and lib.frozen == 2 and lib.sign_offs == [{"rev": 2, "sub": "u_a", "at": 9.0}]
    # Version 1 is the plan again, still asking, and u_a's sign-off still counts.
    sd.sync(db, pid, **net)
    assert [(v["version"], v["state"], v["library_rev"]) for v in db.plan_versions(pid)] == [(1, "asking", 2)]
    assert plans.gate(db, plans.get(db, pid))["state"] == "ready"
    # A draft started again is the version's text, once, with nothing of the discarded one to send.
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    sd.sync(db, pid, **net)
    assert DraftReplica.open(db, DOC).sections() == version
    assert not live_docs.unsent(db, DOC)


@pytest.mark.variant("regression 2026-12-06: a version frozen after text was typed in the Library's draft was "
                     "recorded over the previous version's text and could not be approved or built")
def test_a_version_frozen_after_text_was_typed_in_the_library_draft_is_that_text_and_can_be_built(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    comment = {"id": 91, "rev": lib.rev, "author": "u_a", "kind": "comment", "request": True,
               "text": "Clarify ownership.", "status": "open", "at": 8.0,
               "anchor": {"kind": "section", "section": "lede"}, "replies": []}
    lib.threads.append(comment)
    sd.sync(db, pid, **net)
    assert plans.gate(db, plans.get(db, pid))["state"] == "changes_requested"
    lib.sign_offs.append({"rev": 2, "sub": "u_a", "at": 9.0})
    sd.sync(db, pid, **net)
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    sd.sync(db, pid, **net)

    # A teammate types in the Library's draft; nothing is written in the draft here, and with no
    # relay connected the typing doesn't reach this machine's copy of the draft either.
    sd.relays.pop(DOC, None)
    lib.draft.insert("summary", 0, "Typed there. ")
    asked = plans.ask_for_approval(db, pid, plans.get(db, pid)["rev"], approval=PERSON_IN_APP)

    # Version 2 is the text the Library froze, at the revision it came in as here.
    two = db.plan_versions(pid)[-1]
    assert (two["version"], two["library_rev"], two["rev"]) == (2, 3, asked["rev"])
    assert "Typed there. " in plan_docs.revision(db, pid, two["rev"])["markdown"]
    # The reader shows the version's text, not this machine's copy of the draft, which the typing never reached.
    shown = {s["id"]: s["markdown"] for s in plans.to_dto(db, plans.get(db, pid))["sections"]}
    assert shown["summary"].startswith("Typed there. ")
    # Neither the open feedback nor the approval on version 1 decides the new review.
    assert plans.gate(db, plans.get(db, pid))["state"] == "waiting"
    assert shared_reader.read(DOC, **net)["gate"]["state"] == "waiting"
    lib.threads.append({**comment, "id": 92, "rev": lib.rev, "at": 9.5})
    sd.sync(db, pid, **net)
    assert plans.gate(db, plans.get(db, pid))["state"] == "changes_requested"
    assert shared_reader.read(DOC, **net)["gate"]["state"] == "changes_requested"
    lib.sign_offs.append({"rev": 3, "sub": "u_a", "at": 10.0})
    sd.sync(db, pid, **net)
    plans.approve_version(db, pid, 2, approval=PERSON_IN_APP)
    plans.build(db, pid, 2, approval=PERSON_IN_APP)
    assert [(v["version"], v["state"]) for v in db.plan_versions(pid)] == [(1, "archived"), (2, "building")]


@pytest.mark.variant("a cached missing draft route must still refuse to reopen and withdraw sign-offs on the next call")
def test_older_library_preserves_signoffs_when_required(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=False)
    asking(db, pid, lib, net, [{"sub": "u_a"}])
    signed = {"rev": 2, "sub": "u_a", "at": 9.0}
    lib.sign_offs.append(signed)
    sd.sync(db, pid, **net)

    for _ in range(2):  # First discover the missing route, then use the cached result.
        with pytest.raises(ServiceError) as exc:
            sd.open_draft(db, pid, preserve_signoffs=True, **net)
        assert exc.value.code == "draft_unsupported"
    assert sent(backend, f"POST {DESIGN}/draft") == [{"rev": 2}]
    assert lib.sign_offs == [signed]
    assert lib.frozen == 2 and not sent(backend, f"POST {DESIGN}/reopen")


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


def test_a_library_without_the_discard_route_keeps_its_draft_and_the_person_is_told(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=False)
    asking(db, pid, lib, net, [])
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]

    # The Library can't take its draft back: discarded here only, and the reply says so.
    assert plans.discard_draft(db, pid, approval=PERSON_IN_APP)["library_draft_kept"] is True
    assert plans.phase(db, pid) != "draft" and lib.frozen is None
    assert sent(backend, f"DELETE {DESIGN}/draft?rev=2") == [{}]

    # Remembered for the process: the next discard doesn't ask it again, and still says so.
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    assert plans.discard_draft(db, pid, approval=PERSON_IN_APP)["library_draft_kept"] is True
    assert len(sent(backend, f"DELETE {DESIGN}/draft?rev=2")) == 1


def test_a_discard_the_library_fails_discards_nothing_here(db, library, backend):  # noqa: F811
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [])
    assert plans.start_draft(db, pid, author=plan_docs.PERSON)["started"]
    draft_rev = plans.get(db, pid)["rev"]
    backend.routes[f"DELETE {DESIGN}/draft?rev=2"] = lambda f, h: (409, {"error": "conflict"})

    with pytest.raises(ServiceError) as refused:
        plans.discard_draft(db, pid, approval=PERSON_IN_APP)
    assert refused.value.code == "library_refused"
    assert plans.phase(db, pid) == "draft" and plans.get(db, pid)["rev"] == draft_rev and lib.frozen is None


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


def test_a_teammates_sign_off_on_a_replaced_version_is_refused_as_stale_naming_the_newer_one(db, library):
    pid, lib, net = library(newer=True)
    asking(db, pid, lib, net, [{"sub": "user_1"}])
    lib.freeze_on_sign_off = True

    with plan_outbox.writing(db, None, None), pytest.raises(ServiceError) as refused:
        shared_reader.sign_off(DOC, 2, **net)
    assert refused.value.code == "stale" and refused.value.extra["rev"] == 3
    assert lib.sign_offs == []
