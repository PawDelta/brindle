"""The plan-ownership contract (docs/specs/plan-ownership.md): the canonical
fixtures under tests/fixtures/plan_ownership/, one file per message, named
<route>.<request|reply|refusal code>.json. The top level is the server hop
(pawdelta-web runs the same files through its real handlers); local/ is the
daemon's answer to the app. brindle builds each server request, reads each
server reply into its DTO, and passes each refusal on to the app."""

import json
from pathlib import Path

import pytest

from brindle import plan_ownership as po
from brindle.service.dto import PlanOwnershipDTO, PlanOwnershipReplyDTO

FIXTURES = Path(__file__).parent / "fixtures" / "plan_ownership"
DOC = "doc_plan1"


def messages(folder: Path, action: str) -> dict[str, dict]:
    """``{kind: message}`` for ``action``'s files in ``folder``: request, reply and each refusal code."""
    return {p.name[len(action) + 1:-len(".json")]: json.loads(p.read_text())
            for p in folder.glob(f"{action}.*.json")}


def round_trip(action: str) -> None:
    server, local = messages(FIXTURES, action), messages(FIXTURES / "local", action)
    request, reply = server.pop("request"), server.pop("reply")
    # brindle builds exactly the request the server is tested with.
    assert po.request(action, DOC, request["body"]) == request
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
    # Each server refusal reaches the app with its status, code and extra fields (who won a race).
    for code, answer in server.items():
        err = po.refusal(answer["status"], answer["body"])
        assert (err.http_status, err.to_json()) == (local[code]["status"], local[code]["body"])


def test_take_request_and_reply_round_trip_between_brindle_and_server_models():
    round_trip(po.TAKE)


@pytest.mark.variant("each route's fixtures hold what take's lack: an assignment, a build claim, a release, "
                     "an unassigned owner, a stale rev, a local-only refusal, and progress with no local route")
@pytest.mark.parametrize("action", [po.ASSIGN, po.BUILD, po.RELEASE, po.ADMIN_RELEASE, po.PROGRESS])
def test_every_other_route_fixture_round_trips(action):
    round_trip(action)
