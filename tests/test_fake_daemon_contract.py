"""The fake daemon's Team chat answers against the real daemon's.

tests/fixtures/fake_daemon_contract/<route>.json is the shape of the real daemon's answer to each Team chat
route the app's client uses (scripts/record_daemon_contract.py records it against the real server code);
fake.json is what app/src/test/fakeDaemon.ts answers to the same routes (app/src/test/fakeDaemonContract.test.ts
writes it, and fails when the fake's answers change until it is written again). The recorded real and fake answers must match."""

import copy
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("record_daemon_contract", ROOT / "scripts/record_daemon_contract.py")
contract = importlib.util.module_from_spec(spec)
sys.modules["record_daemon_contract"] = contract
spec.loader.exec_module(contract)

FIXTURES = ROOT / "tests" / "fixtures" / "fake_daemon_contract"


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


def all_differences(real: dict[str, dict], fakes: dict[str, dict]) -> set[str]:
    return {f"{route}: {d}" for route in contract.ROUTES for d in contract.differences(real[route], fakes[route])}


def test_the_fake_daemon_matches_the_real_contract():
    real, fakes = recorded(), fake()
    assert set(real) == set(contract.ROUTES), "record again: uv run python scripts/record_daemon_contract.py"
    assert set(fakes) == set(contract.ROUTES), "call the route in app/src/test/fakeDaemonContract.test.ts and run it with -u"
    assert not (differences := sorted(all_differences(real, fakes))), "\n".join(differences)


def test_a_field_only_the_fake_sends_is_a_difference():
    """How the fake drifted before: it sent a work request's `request` where the real daemon never did. No
    recorded answer has such a field today, so the main test can't show it is caught."""
    real, fakes = recorded()["chatState"], copy.deepcopy(fake()["chatState"])
    fakes["shape"]["fields"]["request"] = dict(contract.shape("wr_1"), optional=False)
    assert "only in fake: request" in contract.differences(real, fakes)
