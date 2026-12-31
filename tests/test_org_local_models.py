"""Org policy for brindle's local runtime, members' own model servers and hosted
API-key models: design/org-local-models.md.

The contract JSON owns the policy cases, and each runs here once, as a row whose
`why` names the bug it catches: one row per kind (classify), per compatibility
rule and per model-id rule (policies), per website edit."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

from brindle.native import runtime
from brindle.pro import team_policy as tp

CONTRACT = json.loads((Path(__file__).resolve().parent.parent / "design" / "org-local-models.contract.json")
                      .read_text(encoding="utf-8"))


def org(policy: dict) -> tp.Access:
    def names(key):
        value = policy.get(key)
        return None if value is None else tuple(value)
    return tp.Access(org_id="org_1", allowed_providers=names("allowed_providers"),
                     allowed_models=names("allowed_models"), allowed_profiles=names("allowed_profiles"))


def rows(cases, id_of):
    return [pytest.param(*case, id=id_of(*case), marks=pytest.mark.variant(case[-1]["why"])) for case in cases]


@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["classify"]], lambda c: f"{c['kind']}|{c['why']}"))
def test_contract_classify(case):
    assert tp.native_kind(case["api"], case["base_url"], case.get("managed_endpoint")) == case["kind"]


@pytest.mark.parametrize("policy,check", rows(
    [(p, c) for p in CONTRACT["policies"] for c in p["checks"]],
    lambda p, c: f"{p['name']}|{c['kind']}|{c['why']}"))
def test_contract(policy, check):
    allowed = org(policy).allows_native(check.get("profile"), check["kind"], check["model"], check.get("file_id"))
    assert allowed is check["allowed"]


@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["website_edits"]["cases"]], lambda c: c["why"]))
def test_contract_website_edit(case):
    assert not {"native", "ollama"} & set(case["after"])
    before, after = org({"allowed_providers": case["before"]}), org({"allowed_providers": case["after"]})
    for kind in tp.NATIVE_KINDS:
        want = case["on"] if kind == case["switch"] else before.allows_native(None, kind, "m")
        assert after.allows_native(None, kind, "m") is want, kind


@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["older_engine"]["cases"]], lambda c: c["why"]))
def test_only_new_slugs_refuse_native_on_a_provider_only_check(case):
    # What an older engine does, and what every path that still asks refusal("native")
    # (without a kind) must keep doing: deny by default.
    assert org(case).allows("native") is case["native_allowed"]


# ── identifying the person's own GGUF ───────────────────────────────────────

@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_registered_gguf_is_named_by_its_digest_until_the_file_changes(tmp_path, monkeypatch):
    monkeypatch.setattr(runtime, "_root", lambda: tmp_path / "runtime")
    directory = tmp_path / "weights"
    directory.mkdir()
    weights = directory / "mine.gguf"
    weights.write_bytes(b"GGUF one")
    folder = tmp_path / "models"
    folder.symlink_to(directory, target_is_directory=True)
    link = directory / "chosen.gguf"
    link.symlink_to(weights)
    assert runtime.model_file_id(weights) is None     # a policy check never hashes the whole file
    file_id = runtime.register_model_file(folder / link.name)
    assert file_id == "gguf-" + hashlib.sha256(b"GGUF one").hexdigest() == runtime.model_file_id(weights)
    assert runtime.model_file_id(folder / weights.name) == runtime.model_file_id(link) == file_id
    assert runtime.selection(runtime.CUSTOM_MODEL, {"local_runtime_model_path": str(link)}).file_id == file_id
    weights.write_bytes(b"GGUF, rewritten")           # another size: changed whatever the clock's granularity
    assert runtime.model_file_id(weights) is None

    with pytest.raises(ValueError):
        runtime.register_model_file(weights, lambda progress: weights.write_bytes(b"replacement"))
    assert runtime.model_file_id(weights) is None


@pytest.mark.variant("a newly added key pick must not silently become a member's own server")
def test_key_picks_are_hosted():
    from brindle import profiles, worker_models

    for pick in worker_models.CATALOG:
        if pick.how == worker_models.KEY:
            p = profiles._parse(worker_models.profile_text(pick), pick.profile)
            assert tp.native_kind(p.api, p.base_url) == tp.HOSTED_API


@pytest.mark.variant("a frozen hosted route must not inherit an own-server grant from its current profile name")
def test_own_server_admission_and_frozen_route(monkeypatch):
    from brindle import policy, profiles
    from brindle.config import RepoConfig
    from brindle.service.routing import RoutingPolicy

    p = tp.OrgPolicy("org_1", 1, allowed_providers=(tp.OWN_SERVER,))
    monkeypatch.setattr(tp.ProPolicy, "policy", lambda self: p)
    monkeypatch.setattr(policy, "plugin", lambda cfg, root: tp.ProPolicy(root))
    name = "dev.qwen3-coder"
    assert policy.assign_decision(RepoConfig(), "", name, "task", "assign").allowed
    profile = profiles.load_profile(name)
    gate = RoutingPolicy.load("")
    assert gate.policy_refusal(profile, profile.provider, profile.model) is None
    profile.base_url = "https://openrouter.ai/api/v1"
    assert gate.policy_refusal(profile, profile.provider, profile.model)
    assert not tp.Access().allows_native(None, "unknown", profile.model)


def test_managed_model_and_endpoint_are_judged_together(monkeypatch):
    from brindle import profiles, worker_models
    from brindle.pro import managed_models

    pick = worker_models.find("local-qwen3-coder")
    profile = profiles.load_profile(pick.profile)
    managed = managed_models.Managed("org_1", tp.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1", model_ids=("company-model",)), False)
    monkeypatch.setattr(managed_models, "current", lambda root: managed)
    access = tp.Access(org_id="org_1", allowed_providers=(tp.HOSTED_API,), allowed_models=("company-model",),
                       managed=managed)
    assert tp.profile_kind(profile, "") == tp.HOSTED_API
    profile.base_url = None     # let managed routing supply both fields
    assert access.allows_native_profile(profile, profile.model)


def test_size_fallback_skips_a_disallowed_local_server(monkeypatch):
    from brindle import profiles, worker_models
    from brindle.native import runner

    access = tp.Access(org_id="org_1", allowed_providers=("claude", tp.LOCAL_RUNTIME))
    monkeypatch.setattr(tp, "access", lambda root: access)
    monkeypatch.setattr(runner, "served", lambda profile: False)
    monkeypatch.setattr(worker_models, "_ready", lambda *args: True)
    pick = worker_models.find("local-qwen3-coder")
    profile = profiles.load_profile(runtime.DEVELOPER_PROFILE)
    profile.fallback = [pick.profile, "dev.claude-haiku"]
    assert not worker_models.ready(pick, [])
    assert profiles.local_fallback(profile) == "dev.claude-haiku"


def test_personal_routing_admits_the_managed_user_model(db, repo, monkeypatch):
    from brindle import autopilot, config, policy
    from brindle.pro import managed_models
    from brindle.service.routing import RoutingPolicy

    name = "my-server"
    for folder, model in [(config.user_profiles_dir(), "personal"), (repo / ".brindle/agents", "company-model")]:
        folder.mkdir(parents=True, exist_ok=True)
        (folder / f"{name}.md").write_text(f"---\nprovider: native\nmodel: {model}\n---\n")
    managed = managed_models.Managed("org_1", tp.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1", model_ids=("replacement", "company-model")), False)
    org = tp.OrgPolicy("org_1", 1, allowed_providers=(tp.HOSTED_API,), allowed_models=("replacement",))
    monkeypatch.setattr(tp.ProPolicy, "policy", lambda self: org)
    monkeypatch.setattr(policy, "plugin", lambda cfg, root: tp.ProPolicy(root))
    monkeypatch.setattr(managed_models, "current", lambda root: managed)
    gate = RoutingPolicy.load(str(repo), user_library=True)
    monkeypatch.setattr(managed_models, "current", lambda root: None)  # preview keeps its route
    cfg = config.RepoConfig(routing={"light": [name]}, routing_locked={"light": True})
    picked, _, _ = autopilot._route_by_weight(
        db, cfg, str(repo), "light", None, None, preview=True, user_library=True,
        policy={"model_fields": gate._fields, "managed": gate.managed, "availability": lambda name: None})
    assert picked == name


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_reused_server_cannot_switch_away_from_the_admitted_file(tmp_path, monkeypatch):
    from brindle import agents, config, profiles
    from brindle.native import client, local_models, runner

    monkeypatch.setattr(runtime, "_root", lambda: tmp_path / "runtime")
    path = tmp_path / "mine.gguf"
    path.write_bytes(b"GGUF one")
    config.set_user("local_runtime_model_path", str(path))
    access = tp.Access(org_id="org_1", allowed_providers=(tp.LOCAL_RUNTIME,),
                       allowed_models=(runtime.register_model_file(path),))
    monkeypatch.setattr(tp, "access", lambda root: access)
    custom, = local_models.runtime_models()
    assert custom.name == runtime.CUSTOM_MODEL and not custom.refused
    profile = profiles.load_profile(f"dev.{runtime.CUSTOM_MODEL}")
    endpoint = runner.endpoint_for(profile)
    endpoint.file_id = agents._check_launch_model("", profile.provider, profile.model, profile)
    path.write_bytes(b"GGUF replacement")
    monkeypatch.setattr(runner, "llama_status", lambda *a: pytest.fail("probed a different model"))
    with pytest.raises(client.ClientError):
        client.Client(endpoint).complete(None, [], [])
    with pytest.raises(agents.AgentError):
        agents._check_launch_model("", profile.provider, profile.model, profile)
