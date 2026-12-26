import json
import shutil
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from brindle import agents, cascade, config, doctor, git, keystore, model_access, model_availability, model_catalog, paths, profiles, provider_health, quota, routing_rules
from brindle.cli import app
from brindle.daemon.app import build_app
from brindle.service.errors import ServiceError


FIXTURE = Path(__file__).parent / "fixtures" / "agents_routing"


@pytest.fixture
def routing_setup(monkeypatch, tmp_path):
    settings = tmp_path / ".brindle"
    library = settings / "agents"
    library.mkdir(parents=True)
    shutil.copyfile(FIXTURE / "review.gpt-luna.md", library / "review.gpt-luna.md")
    accounts = {"claude": "paid", "codex": "free"}

    def model_problem(name, ws, *, skip_unrunnable=False, **kwargs):
        profile = profiles.load_profile(name, ws.repo_root)
        if skip_unrunnable and profile.provider == "codex" and accounts.get("codex") == "free":
            return model_access.unrunnable("codex", profile.model, {})
        return None

    def health(provider, **kwargs):
        state = provider_health.OK if provider in accounts else provider_health.NOT_INSTALLED
        return provider_health.Health(state, None, "")

    monkeypatch.setattr(model_access, "_codex_free_plan", lambda env: accounts.get("codex") == "free")
    monkeypatch.setattr(agents, "model_problem", model_problem)
    monkeypatch.setattr(provider_health, "check", health)
    monkeypatch.setattr(quota, "headroom", lambda *args: 0)

    def configure(values):
        (settings / "config.json").write_text(json.dumps(values))

    return str(tmp_path), accounts, configure


@pytest.fixture
def fixture_rules(monkeypatch):
    def apply_rule(size, rule, pool, *, pins=()):
        allowed = [name for name in pool if name not in rule.get("avoid", [])]
        preferred = (rule.get("always"), rule.get("if_busy"))
        return list(dict.fromkeys(name for name in (*pins, *preferred, *allowed) if name in allowed))

    # The cascade imports this function by name. Patch both references so the
    # fake is restored even when these tests run first in a fresh worker.
    monkeypatch.setattr(routing_rules, "apply_rule", apply_rule)
    monkeypatch.setattr(cascade, "apply_rule", apply_rule)


def test_pinned_reviewer_matches_fixture(brindle_home, routing_setup, monkeypatch):
    repo, _, configure = routing_setup
    scenario = FIXTURE / "unavailable-reviewer"
    configure(json.loads((scenario / "config.json").read_text()))

    monkeypatch.setattr(git, "main_repo_root", lambda path: repo)
    result = CliRunner().invoke(app, ["agents", "doctor", "--json"])
    assert result.exit_code == 0, result.output
    expected = json.loads((scenario / "doctor.json").read_text())
    assert json.loads(result.output) == expected

    token = "t" * 43
    client = TestClient(build_app(token), headers={"Authorization": f"Bearer {token}"})
    params = {"repo": repo}
    path = "/v1/agents/doctor"
    response = client.get(path, params=params)
    assert response.status_code == 200
    assert response.json() == expected
    finding, = response.json()["findings"]
    kept = client.put(path, params=params, json=finding)
    assert kept.status_code == 200
    assert client.get(path, params=params).json()["findings"][0]["acknowledged"]


@pytest.mark.variant("a healthy setup must report no findings, catching false-positive doctor checks")
def test_clean_setup_has_no_findings(db, routing_setup):
    repo, _, _ = routing_setup

    assert not doctor.agent_findings(db, repo).findings


@pytest.mark.variant("a built-in fallback cannot detect a runnable custom Always choice missing from the reviewer pool")
def test_blocked_reviewer_uses_custom_rule_choice(db, routing_setup, fixture_rules, monkeypatch):
    repo, _, configure = routing_setup
    source = (FIXTURE / "review.gpt-luna.md").read_text()
    (Path(repo) / ".brindle/agents/review.custom.md").write_text(
        source.replace("name: review.gpt-luna", "name: review.custom")
        .replace("extends: review.gpt", "extends: review.claude-sonnet.high").replace("gpt-6-luna", "sonnet"))
    configure({"review_profile": "review.gpt-luna", "routing_rules": {"reviewer": {"always": "review.custom"}}})

    finding, = doctor.agent_findings(db, repo).findings
    assert finding.fallback == {"reviewer": "review.custom"}
    assert "review.custom" in finding.alternatives

    configure({"review_profile": "review.gpt-luna", "routing_rules": False})

    def custom_only(provider, *, profile, **kwargs):
        state = provider_health.OK if profile == "review.custom" else provider_health.NOT_INSTALLED
        return provider_health.Health(state, None, "")

    monkeypatch.setattr(provider_health, "check", custom_only)
    legacy, = doctor.agent_findings(db, repo).findings
    assert legacy.fallback == {"reviewer": None}
    assert "review.custom" not in legacy.alternatives


@pytest.mark.variant("the page asks on every load: a rule must not make it read stored keys or call its model gone")
def test_checking_a_rule_reads_no_stored_key(db, brindle_home, tmp_path, monkeypatch):
    config.set_user("routing_rules", {"medium": {"always": "dev.gpt-sol"}})
    monkeypatch.setattr(provider_health, "check", lambda *a, **kw: provider_health.Health(provider_health.OK, None, ""))
    monkeypatch.setattr(model_catalog, "newer_versions", lambda model: [model + "-99"])
    monkeypatch.setattr(agents._model_checker, "check",
                        lambda *a, **kw: model_availability.Availability("unavailable", "not listed"))
    asked = []
    monkeypatch.setattr(keystore, "get_key", asked.append)
    findings = doctor.agent_findings(db, str(tmp_path), user_only=True).findings
    assert (asked, findings) == ([], [])


def test_worker_findings_respect_weight_ceiling(db, routing_setup, fixture_rules):
    repo, _, configure = routing_setup
    configure({"max_weight": "medium", "agent_models": {
        "developer": {"medium": ["dev.gpt-luna", "dev.claude-opus"]},
        "qa": {"medium": ["dev.claude-opus"]},
    }, "routing_rules": {"medium": {"always": "dev.claude-opus"}}})

    findings = {finding.agent: finding for finding in doctor.agent_findings(db, repo).findings}
    assert set(findings) == {"developer", "qa", None}
    for finding in findings.values():
        assert finding.fallback == {"medium": "dev.claude-sonnet"}
        assert "dev.claude-opus" not in finding.alternatives


def test_avoid_does_not_warn_when_an_allowed_model_is_temporarily_limited(db, routing_setup, fixture_rules, monkeypatch):
    repo, _, configure = routing_setup
    configure({"routing_rules": {"medium": {"avoid": ["dev.claude-sonnet"]}}})
    other_state = provider_health.RATE_LIMITED

    def health(provider, *, profile, **kwargs):
        state = {"dev.claude-sonnet": provider_health.OK, "dev.claude-haiku": other_state}.get(
            profile, provider_health.NOT_INSTALLED)
        return provider_health.Health(state, None, "")

    monkeypatch.setattr(provider_health, "check", health)
    assert not doctor.agent_findings(db, repo).findings

    other_state = provider_health.NOT_INSTALLED
    finding, = doctor.agent_findings(db, repo).findings
    assert finding.model == "dev.claude-sonnet"
    assert finding.fallback == {"medium": None}


def test_backup_warning_requires_multiple_providers(db, routing_setup, fixture_rules):
    repo, accounts, configure = routing_setup
    configure({"routing_rules": {"medium": {"always": "dev.claude-sonnet", "if_busy": "dev.gpt-sol"}}})
    assert not doctor.agent_findings(db, repo).findings

    accounts["opencode"] = "paid"
    finding, = doctor.agent_findings(db, repo).findings
    assert finding.agent is None
    assert finding.sizes == ["medium"]
    assert finding.model == "dev.gpt-sol"
    assert finding.fallback == {"medium": "dev.claude-sonnet"}

    accounts.clear()
    finding, = doctor.agent_findings(db, repo).findings
    assert finding.model == "dev.claude-sonnet"
    assert finding.fallback == {"medium": None}


def test_acknowledgement_clears_when_cause_or_availability_changes(db, routing_setup, monkeypatch):
    repo, accounts, configure = routing_setup
    configure({"review_profile": "review.gpt-luna"})
    finding, = doctor.agent_findings(db, repo).findings
    kept, = doctor.agent_findings(db, repo, keep=finding).findings
    assert kept.acknowledged
    # A saved Windows folder may use another casing than the current lookup.
    monkeypatch.setattr(paths, "windows", lambda: True)
    with db.tx() as conn:
        conn.execute("UPDATE agent_doctor_acknowledgements SET repo=?", (repo.upper(),))
    assert doctor.agent_findings(db, repo).findings[0].acknowledged

    del accounts["codex"]
    changed, = doctor.agent_findings(db, repo).findings
    assert not changed.acknowledged
    assert changed.reason != finding.reason
    with pytest.raises(ServiceError) as error:
        doctor.agent_findings(db, repo, keep=finding)
    assert error.value.http_status == 409

    accounts["codex"] = "free"
    assert not doctor.agent_findings(db, repo).findings[0].acknowledged
    assert doctor.agent_findings(db, repo, keep=finding).findings[0].acknowledged
    accounts["codex"] = "paid"
    assert not doctor.agent_findings(db, repo).findings

    accounts["codex"] = "free"
    assert not doctor.agent_findings(db, repo).findings[0].acknowledged
