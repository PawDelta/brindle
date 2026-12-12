"""The fake daemon's Team chat answers against the real daemon's.

tests/fixtures/fake_daemon_contract/<route>.json is the shape of the real daemon's answer to each Team chat
route the app's client uses (scripts/record_daemon_contract.py records it against the real server code);
fake.json is what app/src/test/fakeDaemon.ts answers to the same routes (app/src/test/fakeDaemonContract.test.ts
writes it, and fails when the fake's answers change until it is written again). Every difference between the
two is a failure unless an open finding in docs/design/team-chat/findings/fake-daemon.md lists it, and a
finding that lists a difference which no longer happens is one too: set it fixed, or take the line out."""

import copy
import importlib.util
import json
import re
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("record_daemon_contract", ROOT / "scripts/record_daemon_contract.py")
contract = importlib.util.module_from_spec(spec)
sys.modules["record_daemon_contract"] = contract
spec.loader.exec_module(contract)

FIXTURES = ROOT / "tests" / "fixtures" / "fake_daemon_contract"
FINDINGS = ROOT / "docs" / "design" / "team-chat" / "findings" / "fake-daemon.md"
# findings/README.md's format, as scripts/team_chat_browser_journey.py reads it: a heading, then one bullet per field.
ENTRY = re.compile(r"^## (F-[a-z0-9]+(?:-[a-z0-9]+)*-\d+)\b", re.M)
FIELD = re.compile(r"^- ([a-z][a-z ()/]*): (.*?)\s*$", re.M | re.I)
# A difference the entry is about: a code line in its ### Actual list.
LISTED = re.compile(r"^- `([^`]+)`\s*$", re.M)


def recorded() -> dict[str, dict]:
    got = {}
    for path in sorted(FIXTURES.glob("*.json")):
        if path.name != "fake.json":
            kept = json.loads(path.read_text())
            got[kept["route"]] = {k: v for k, v in kept.items() if k in ("status", "shape", "bytes")}
    return got


def fake() -> dict[str, dict]:
    got = {}
    for route, answers in json.loads((FIXTURES / "fake.json").read_text()).items():
        for a in answers:
            got[route] = contract.merge_answers(got.get(route), contract.answer_shape(a["status"], a["body"], a["content_type"]))
    return got


def known() -> set[str]:
    """The open findings' differences, each ``<route>: <difference>`` as their ### Actual lists give them."""
    text = FINDINGS.read_text()
    heads = list(ENTRY.finditer(text))
    out: set[str] = set()
    for i, head in enumerate(heads):
        body = text[head.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        fields: dict[str, str] = {}
        for f in FIELD.finditer(body):
            fields.setdefault(f.group(1).strip().lower(), f.group(2))
        actual = body.split("### Actual", 1)[1].split("\n### ", 1)[0] if "### Actual" in body else ""
        if fields.get("state") == "open":
            out.update(LISTED.findall(actual))
    return out


def all_differences(real: dict[str, dict], fakes: dict[str, dict]) -> set[str]:
    return {f"{route}: {d}" for route in contract.ROUTES for d in contract.differences(real[route], fakes[route])}


def test_the_recording_and_the_fake_answer_every_route():
    assert set(recorded()) == set(contract.ROUTES), "record again: uv run python scripts/record_daemon_contract.py"
    assert set(fake()) == set(contract.ROUTES), "call the route in app/src/test/fakeDaemonContract.test.ts and run it with -u"


def test_every_difference_from_the_real_daemon_is_an_open_finding():
    found, listed = all_differences(recorded(), fake()), known()
    unlisted, gone = sorted(found - listed), sorted(listed - found)
    assert not unlisted, ("the fake daemon differs from the real one where no open finding in "
                          f"{FINDINGS.relative_to(ROOT)} says so:\n" + "\n".join(unlisted))
    assert not gone, ("an open finding lists a difference that no longer happens (set the finding fixed, or take "
                      "the line out):\n" + "\n".join(gone))


def _field(node: dict, name: str, value, optional: bool = False) -> dict:
    node = copy.deepcopy(node)
    node["fields"][name] = dict(contract.shape(value), optional=optional)
    return node


@pytest.mark.parametrize("change, expected", [
    # The real daemon sends a field the fake never does.
    ("real", "missing in fake: contract_probe"),
    # The fake sends a field the real daemon never did (how it drifted: a work request's `request`).
    ("fake", "only in fake: contract_probe"),
    # The fake leaves out, sometimes, a field the real daemon always sends.
    ("fake-sometimes", "optional in fake: on"),
])
def test_a_changed_answer_is_a_difference_no_finding_lists(change, expected):
    real, fakes = recorded()["chatState"], fake()["chatState"]
    if change == "real":
        real = dict(real, shape=_field(real["shape"], "contract_probe", "x"))
    elif change == "fake":
        fakes = dict(fakes, shape=_field(fakes["shape"], "contract_probe", "x"))
    else:
        fakes = contract.merge_answers(fakes, contract.answer_shape(200, {"link": "live"}))
    assert expected in contract.differences(real, fakes)
    assert f"chatState: {expected}" not in known()
