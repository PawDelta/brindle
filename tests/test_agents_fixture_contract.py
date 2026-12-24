"""Canonical Agents Preview inputs and daemon replies, shared with the app's FakeDaemon."""

import json
import os
import shutil
import time
from pathlib import Path
from typing import Literal

import pytest
from pydantic import TypeAdapter
from starlette.testclient import TestClient
from typing_extensions import TypedDict

from brindle import agents, doctor, learning, limit_report, local_setup, model_access, providers, quota
from brindle.config import load_repo_config
from brindle.daemon.app import build_app
from brindle.model_availability import Availability
from brindle.pro import license
from brindle.quota import Quota, Window
from brindle.service.dto import AgentsDoctorDTO, RoutingDTO

FIXTURES = Path(__file__).parent / "fixtures" / "agents_routing"
PREVIEWS = {
    "plan-free", "plan-pro", "plan-team", "plan-enterprise", "codex-paid", "codex-free", "codex-off",
    "antigravity-off", "antigravity-hydrogen", "antigravity-full", "usage-26", "usage-75", "usage-80",
    "usage-100", "new-user", "upgrade", "unavailable-reviewer",
}


class Accounts(TypedDict):
    plan: Literal["free", "pro", "team", "enterprise"]
    claude: Literal["paid", "off"]
    codex: Literal["paid", "free", "off"]
    antigravity: Literal["off", "hydrogen", "full"]
    native: Literal["on", "off"]


def read_reply(path, model):
    wire = path.read_bytes()
    reply = model.model_validate_json(wire, strict=True)
    assert reply.model_dump(mode="json", exclude_unset=True) == json.loads(wire), path
    return json.loads(wire)


def scenario_groups():
    names = PREVIEWS | {p.name for p in FIXTURES.iterdir() if p.is_dir() and p.name != "transcripts"}
    groups = {}
    for name in sorted(names):
        inputs = tuple((FIXTURES / name / file).read_bytes() for file in ("accounts.json", "config.json", "usage.json"))
        groups.setdefault((name == "new-user", inputs), []).append(name)
    return [pytest.param(group, id="+".join(group)) for group in groups.values()]


def load_scenario(name, settings, monkeypatch, **changed_accounts):
    """Install a scenario's files in ``settings`` (a repo's .brindle, or brindle's home), its clock
    and its account facts; its usage readings are the caller's."""
    folder = FIXTURES / name
    library = settings / "agents"
    library.mkdir(parents=True, exist_ok=True)
    if name != "new-user":
        for definition in FIXTURES.glob("*.md"):
            shutil.copyfile(definition, library / definition.name)
    config = (folder / "config.json").read_text()
    (settings / "config.json").write_text(config)
    accounts = TypeAdapter(Accounts).validate_json((folder / "accounts.json").read_bytes(), strict=True)
    accounts.update(changed_accounts)
    usage = json.loads((folder / "usage.json").read_text())
    now = usage["now"]
    plan = accounts["plan"]
    features = {"free": set(), "enterprise": {"learning", "audit"}}.get(plan, {"learning"})
    entitlement = license.Entitlement("preview", "preview", plan, "active", frozenset(features),
                                      1, now, now + 86400, "preview")
    installed = [p for p in doctor.CLI_INSTALL if accounts.get(p, "off") != "off"]
    agy_models = {"off": frozenset(), "hydrogen": frozenset({"gemini-4-hydrogen"}),
                  "full": frozenset({"gemini-4-hydrogen", "gemini-4-argon"})}[accounts["antigravity"]]
    monkeypatch.setattr(quota.time, "time", lambda: now)
    # Reset times in skip reasons read in UTC, so the recorded replies match on any machine's timezone.
    monkeypatch.setattr(limit_report, "when", lambda ts: "unknown" if ts is None
                        else time.strftime("%Y-%m-%d %H:%M", time.gmtime(ts)))
    monkeypatch.setattr(license, "current", lambda **kw: entitlement)
    monkeypatch.setattr(learning, "plugin", lambda *args: None)
    monkeypatch.setattr(doctor, "signin_providers", lambda: installed)
    monkeypatch.setattr(providers, "signed_out", lambda provider, env=None: None)
    monkeypatch.setattr(providers, "unusable", lambda provider, env=None: None if provider in installed else "missing")
    monkeypatch.setattr(providers, "agy_account_models", lambda *args, **kw: agy_models)
    monkeypatch.setattr(local_setup, "memory_problem", lambda profile: None)
    monkeypatch.setattr(model_access, "_codex_free_plan", lambda env: accounts["codex"] == "free")
    monkeypatch.setattr(agents._model_checker, "check", lambda *args, **kw: Availability("unverified", ""))
    return accounts, usage


@pytest.mark.variant("distinct scenario inputs exercise account, quota, preference and plan decisions")
@pytest.mark.parametrize("names", scenario_groups())
def test_agents_preview_scenarios_round_trip(brindle_home, tmp_path, monkeypatch, names):
    repo = tmp_path / names[0]
    accounts, usage = load_scenario(names[0], repo / ".brindle", monkeypatch)
    readings = {}
    for provider, entry in usage["providers"].items():
        reading = Quota(provider, [Window(**w) for w in entry["windows"]], updated_at=entry["updated_at"])
        assert accounts[provider] != "off" and reading.updated_at <= usage["now"]
        readings[provider] = reading
    monkeypatch.setattr(quota, "get", lambda provider, **kw: readings.get(provider))
    monkeypatch.setattr(quota, "headroom", lambda provider, *args: 100 if accounts.get(provider) == "on" else 0)

    token = "t" * 43
    client = TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})
    for route, fixture, dto in (("/v1/routing", "routing.json", RoutingDTO),
                                ("/v1/agents/doctor", "doctor.json", AgentsDoctorDTO)):
        reply = client.get(route, params={"repo": str(repo)})
        assert reply.status_code == 200, reply.text
        for scenario in names:
            expected = FIXTURES / scenario / fixture
            if os.environ.get("AGENTS_RECORD") == "1" and reply.json() != (old := read_reply(expected, dto)):
                new = {**old, **{k: v for k, v in reply.json().items() if v != old.get(k)}}   # in the recorded order
                expected.write_text(json.dumps(new, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
            assert reply.json() == read_reply(expected, dto), expected


@pytest.mark.variant("single-scope previews cannot catch a local clear dropping a different size's shared rule")
def test_local_rule_replaces_one_size_and_preserves_other_scoped_rules(brindle_home, tmp_path):
    shared = tmp_path / ".brindle"
    shared.mkdir()
    (shared / "config.json").write_text(json.dumps({
        "routing_rules": {"medium": {"avoid": ["dev.gemini"]}, "heavy": {"always": "dev.claude-opus"}},
    }))
    (shared / "config.local.json").write_text('{"routing_rules": {"medium": {}}}')
    assert load_repo_config(tmp_path).routing_rules == {"medium": {}, "heavy": {"always": "dev.claude-opus"}}
