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


def test_every_difference_from_the_real_daemon_is_an_open_finding():
    real, fakes = recorded(), fake()
    assert set(real) == set(contract.ROUTES), "record again: uv run python scripts/record_daemon_contract.py"
    assert set(fakes) == set(contract.ROUTES), "call the route in app/src/test/fakeDaemonContract.test.ts and run it with -u"
    found, listed = all_differences(real, fakes), known()
    unlisted, gone = sorted(found - listed), sorted(listed - found)
    assert not unlisted, ("the fake daemon differs from the real one where no open finding in "
                          f"{FINDINGS.relative_to(ROOT)} says so:\n" + "\n".join(unlisted))
    assert not gone, ("an open finding lists a difference that no longer happens (set the finding fixed, or take "
                      "the line out):\n" + "\n".join(gone))


def test_a_field_only_the_fake_sends_is_a_difference():
    """How the fake drifted before: it sent a work request's `request` where the real daemon never did. No
    recorded answer has such a field today, so the main test can't show it is caught."""
    real, fakes = recorded()["chatState"], copy.deepcopy(fake()["chatState"])
    fakes["shape"]["fields"]["request"] = dict(contract.shape("wr_1"), optional=False)
    assert "only in fake: request" in contract.differences(real, fakes)
