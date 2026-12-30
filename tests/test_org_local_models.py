"""Org policy for brindle's local runtime, members' own model servers and hosted
API-key models: design/org-local-models.md and its contract JSON.

The engine side is stubbed (it raises NotImplementedError), so each test below
is a strict xfail on that: implementing the design turns them into passes, and
the implementer drops STUB. The older-engine test is a guarantee of today's code
and runs as is."""
import json
from pathlib import Path

import pytest

from brindle.native import runtime
from brindle.pro import team_policy as tp

CONTRACT = json.loads((Path(__file__).resolve().parent.parent / "design" / "org-local-models.contract.json")
                      .read_text(encoding="utf-8"))
STUB = [pytest.mark.xfail(raises=NotImplementedError, strict=True, reason="stub: design/org-local-models.md"),
        pytest.mark.variant("stub of design/org-local-models.md: its own lines exist once implemented")]
GGUF = "gguf-" + "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def stub(test):
    for mark in STUB:
        test = mark(test)
    return test


def org(providers, models=None) -> tp.Access:
    return tp.Access(org_id="org_1", allowed_providers=None if providers is None else tuple(providers),
                     allowed_models=None if models is None else tuple(models))


# ── the three kinds ─────────────────────────────────────────────────────────

@stub
def test_reserved_llama_ports_are_brindle_local():
    for model in runtime.MODEL_PORTS:
        assert tp.native_kind("openai", f"http://127.0.0.1:{runtime.MODEL_PORTS[model]}/v1") == tp.LOCAL_RUNTIME


@stub
def test_any_other_non_cloud_url_is_an_own_server():
    for url in ("http://127.0.0.1:11434/v1", "http://localhost:1234/v1", "http://192.168.1.20:8080/v1"):
        assert tp.native_kind("openai", url) == tp.OWN_SERVER


@stub
def test_cloud_apis_and_known_hosted_hosts_are_hosted():
    assert tp.native_kind("bedrock", None) == tp.HOSTED_API
    assert tp.native_kind("vertex", "https://us-east5-aiplatform.googleapis.com") == tp.HOSTED_API
    assert tp.native_kind("openai", "https://openrouter.ai/api/v1") == tp.HOSTED_API
    assert tp.native_kind("openai", None) == tp.HOSTED_API


@stub
def test_separate_switches_allow_one_local_kind_without_the_other():
    acc = org(["brindle-local"])
    assert acc.allows_native(tp.LOCAL_RUNTIME, "qwen3.8-27b")
    assert not acc.allows_native(tp.OWN_SERVER, "qwen3-coder:30b")


# ── compatibility ───────────────────────────────────────────────────────────

@stub
def test_stored_native_still_allows_all_three_kinds():
    assert all(tp.kind_allowed(("native",), kind) for kind in tp.NATIVE_KINDS)


@stub
def test_stored_ollama_allows_own_servers_only():
    assert tp.kind_allowed(("ollama",), tp.OWN_SERVER)
    assert not tp.kind_allowed(("ollama",), tp.LOCAL_RUNTIME)
    assert not tp.kind_allowed(("ollama",), tp.HOSTED_API)


@stub
def test_hosted_key_models_keep_todays_provider_and_model_tests():
    acc = org(["native"], ["z-ai/glm-4.6"])
    assert acc.allows_native(tp.HOSTED_API, "z-ai/glm-4.6")
    assert not acc.allows_native(tp.HOSTED_API, "moonshotai/kimi-k2")
    assert not org(["claude"]).allows_native(tp.HOSTED_API, "z-ai/glm-4.6")


@pytest.mark.variant("compat guarantee: the new slugs never widen a plain `native` check")
@pytest.mark.parametrize("case", CONTRACT["older_engine"]["cases"], ids=lambda c: ",".join(c["allowed_providers"]))
def test_only_new_slugs_refuse_native_on_a_provider_only_check(case):
    # What an older engine does, and what every path that still asks refusal("native")
    # (without a kind) must keep doing: deny by default.
    assert org(case["allowed_providers"]).allows("native") is case["native_allowed"]


# ── model ids ───────────────────────────────────────────────────────────────

@stub
def test_catalog_models_are_allowed_by_name():
    assert tp.local_model_allowed(("qwen3.5-4b",), tp.LOCAL_RUNTIME, "qwen3.5-4b")
    assert not tp.local_model_allowed(("qwen3.5-4b",), tp.LOCAL_RUNTIME, "qwen4-35b")


@stub
def test_own_gguf_is_allowed_by_its_file_id_and_an_unknown_id_is_refused():
    assert tp.local_model_allowed((GGUF,), tp.LOCAL_RUNTIME, runtime.CUSTOM_MODEL, GGUF)
    assert not tp.local_model_allowed((GGUF,), tp.LOCAL_RUNTIME, runtime.CUSTOM_MODEL, None)


@stub
def test_own_gguf_with_no_verified_digest_has_no_id_yet(tmp_path):
    weights = tmp_path / "mine.gguf"
    weights.write_bytes(b"GGUF")
    # A policy check never hashes the whole file: until setup has recorded its digest it has no id.
    assert runtime.model_file_id(weights) is None


@stub
def test_own_server_models_are_allowed_by_the_name_the_server_reports():
    assert tp.local_model_allowed(("qwen3-coder:30b",), tp.OWN_SERVER, "qwen3-coder:30b")
    assert not tp.local_model_allowed(("qwen3-coder:30b",), tp.OWN_SERVER, "qwen3-coder:latest")


# ── the contract the website saves ──────────────────────────────────────────

_CLASSIFY = [pytest.param(c, id=c["why"]) for c in CONTRACT["classify"]]
_CHECKS = [pytest.param(p, c, id=f"{p['name']}|{c['kind']}|{c['model']}|{c.get('file_id') and 'file'}")
           for p in CONTRACT["policies"] for c in p["checks"]]


@stub
@pytest.mark.parametrize("case", _CLASSIFY)
def test_contract_classify(case):
    assert tp.native_kind(case["api"], case["base_url"]) == case["kind"]


@stub
@pytest.mark.parametrize("policy,check", _CHECKS)
def test_contract(policy, check):
    acc = org(policy["allowed_providers"], policy["allowed_models"])
    assert acc.allows_native(check["kind"], check["model"], check.get("file_id")) is check["allowed"]
