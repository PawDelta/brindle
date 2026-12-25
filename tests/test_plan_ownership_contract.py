"""The plan-ownership contract (docs/design/plan-ownership/spec.md): the canonical
fixtures under tests/fixtures/plan_ownership/, one file per message, named
<route>.<request|reply|refusal code>.json (common.<code>.json for the refusals
every route shares). The top level is the server hop (pawdelta-web holds the
same files and runs them through its real handlers); local/ is the daemon's
answer to the app. brindle builds each server request, reads each server reply
into its DTO, and passes each refusal on to the app.

The server hop's files must equal pawdelta-web's copies. Set PAWDELTA_WEB to a
pawdelta-web checkout (and PAWDELTA_WEB_REF to a branch or commit there, to read
its fixtures from git instead of the working tree) to compare them."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from brindle import plan_ownership as po
from brindle.service.dto import PlanOwnershipDTO, PlanOwnershipReplyDTO

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
SERVER_FIXTURES = "tests/fixtures/plan_ownership"   # the same folder in pawdelta-web
DOC = "doc_plan1"


def messages(folder: Path, action: str) -> dict[str, dict]:
    """``{kind: message}`` for ``action``'s files in ``folder``: request, reply and each refusal code."""
    return {p.name[len(action) + 1:-len(".json")]: json.loads(p.read_text())
            for p in folder.glob(f"{action}.*.json")}


def passed_on(server: dict[str, dict], local: dict[str, dict]) -> None:
    """Each server refusal reaches the app with its status, code and extra fields (who won a race)."""
    for code, answer in server.items():
        err = po.refusal(answer["status"], answer["body"])
        assert (err.http_status, err.to_json()) == (local[code]["status"], local[code]["body"]), code


def on_the_wire(monkeypatch, action: str, sent: dict, reply: dict) -> dict:
    """The request ``po._server`` sends for ``sent``, through analysis_docs._call and its masking
    (the signed-in session stood in for, the transport answering ``reply``)."""
    from brindle.pro import analysis_docs as ad
    from brindle.pro import auth

    wire = []

    def authed(client, store, method, path, form=None, **kw):
        wire.append({"method": method, "path": path, "body": None if form is None else dict(form)})
        return reply["status"], reply["body"]
    monkeypatch.setattr(ad, "_session", lambda client=None, store=None: (None, None))
    monkeypatch.setattr(ad, "require_entitlement", lambda store=None: None)
    monkeypatch.setattr(auth, "authed", authed)
    po._server(action, DOC, sent["body"])
    (got,) = wire
    return got


def round_trip(monkeypatch, action: str) -> None:
    server, local = messages(FIXTURES, action), messages(FIXTURES / "local", action)
    request, reply = server.pop("request"), server.pop("reply")
    # brindle builds exactly the request the server is tested with, and with the owner the app showed;
    # and sends it so: masking never touches an identifier such as the repository key.
    for sent in (request, server.pop("request.expected_owner", request)):
        assert po.request(action, DOC, sent["body"]) == sent
        assert on_the_wire(monkeypatch, action, sent, reply) == sent
    # The server's ownership block reads into brindle's DTO and back unchanged.
    block = reply["body"]["ownership"]
    assert PlanOwnershipDTO.model_validate(block).to_json() == block
    # Every refusal the route may give has its fixture, and no other.
    assert set(server) == set(po.REFUSALS[action])
    if not local:
        assert action not in po.LOCAL_ACTIONS
        return
    local_request, local_reply = local.pop("request"), local.pop("reply")
    assert local_request["path"] == po.LOCAL_PATH.format(doc_id=DOC, action=action)
    # The daemon answers the app with the server's block as it came.
    assert PlanOwnershipReplyDTO.model_validate(local_reply["body"]).to_json() == local_reply["body"]
    assert local_reply["body"]["ownership"] == block
    assert set(local) == set(po.REFUSALS[action]) | set(po.LOCAL_REFUSALS.get(action, ()))
    passed_on(server, local)


@pytest.mark.variant("the contract itself: every route's request and reply fixtures round-trip through brindle's and "
                     "the server's models, and each local route's refusal fixtures are exactly its refusal codes; "
                     "the route tests read only some fixtures, so a fixture or DTO that drifted passes them")
def test_take_request_and_reply_round_trip_between_brindle_and_server_models(monkeypatch):
    # Take first, then every other route: each holds what take's fixtures lack (an assignment,
    # a build claim, a release, an unassigned owner, a stale rev, a local-only refusal, progress
    # and sync, which have no local route), then the refusals every route shares.
    for action in (po.TAKE, po.ASSIGN, po.BUILD, po.RELEASE, po.ADMIN_RELEASE, po.MOVE, po.PROGRESS, po.SYNC):
        round_trip(monkeypatch, action)
    server, local = messages(FIXTURES, "common"), messages(FIXTURES / "local", "common")
    assert set(server) == set(po.COMMON_REFUSALS)
    assert set(local) == set(po.LOCAL_COMMON_REFUSALS)
    passed_on({code: server[code] for code in local}, local)


def server_copies(checkout: Path, ref: str | None, folder: str = SERVER_FIXTURES) -> dict[str, str]:
    """``{file name: text}`` of pawdelta-web's fixtures in ``folder``, at ``ref`` or in the working tree."""
    if not ref:
        return {p.name: p.read_text() for p in (checkout / folder).glob("*.json")}

    def git(*args: str) -> str:
        return subprocess.run(["git", "-C", str(checkout), *args], check=True, capture_output=True,
                              text=True).stdout

    return {Path(n).name: git("show", f"{ref}:{n}")
            for n in git("ls-tree", "--name-only", ref, f"{folder}/").split() if n.endswith(".json")}


def canonical(text: str) -> str:
    """One spelling of a JSON message: keys sorted, layout dropped, ``1.0`` still not ``1``."""
    return json.dumps(json.loads(text), sort_keys=True)


@pytest.mark.variant("holds the fixtures to pawdelta-web's copies; covers no brindle code of its own")
def test_server_hop_fixtures_equal_the_servers_copies():
    checkout = os.environ.get("PAWDELTA_WEB")
    if not checkout or not Path(checkout).is_dir():
        pytest.skip("PAWDELTA_WEB names no pawdelta-web checkout to compare the fixtures with")
    theirs = server_copies(Path(checkout), os.environ.get("PAWDELTA_WEB_REF"))
    ours = {p.name: p.read_text() for p in FIXTURES.glob("*.json")}
    assert sorted(ours) == sorted(theirs)
    assert [n for n in sorted(ours) if canonical(ours[n]) != canonical(theirs[n])] == []
