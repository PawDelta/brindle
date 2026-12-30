"""Org policy for brindle's local runtime, members' own model servers and hosted
API-key models: design/org-local-models.md.

The contract JSON owns the policy cases, and each runs here once, as a row whose
`why` names the bug it catches: one row per kind (classify), per compatibility
rule and per model-id rule (policies), per website edit. The engine side is
stubbed (NotImplementedError), so those tests are strict xfails on it, and the
implementer drops STUB. The older-engine rows guard today's code and run as is."""
import hashlib
import json
from pathlib import Path
import sys

import pytest

from brindle.native import runtime
from brindle.pro import team_policy as tp

CONTRACT = json.loads((Path(__file__).resolve().parent.parent / "design" / "org-local-models.contract.json")
                      .read_text(encoding="utf-8"))
STUB = pytest.mark.xfail(raises=NotImplementedError, strict=True, reason="stub: design/org-local-models.md")


def org(policy: dict) -> tp.Access:
    def names(key):
        value = policy.get(key)
        return None if value is None else tuple(value)
    return tp.Access(org_id="org_1", allowed_providers=names("allowed_providers"),
                     allowed_models=names("allowed_models"), allowed_profiles=names("allowed_profiles"))


def rows(cases, id_of):
    return [pytest.param(*case, id=id_of(*case), marks=pytest.mark.variant(case[-1]["why"])) for case in cases]


@STUB
@pytest.mark.parametrize("case", rows([(c,) for c in CONTRACT["classify"]], lambda c: f"{c['kind']}|{c['why']}"))
def test_contract_classify(case):
    assert tp.native_kind(case["api"], case["base_url"], case.get("managed_endpoint")) == case["kind"]


@STUB
@pytest.mark.parametrize("policy,check", rows(
    [(p, c) for p in CONTRACT["policies"] for c in p["checks"]],
    lambda p, c: f"{p['name']}|{c['kind']}|{c['why']}"))
def test_contract(policy, check):
    allowed = org(policy).allows_native(check.get("profile"), check["kind"], check["model"], check.get("file_id"))
    assert allowed is check["allowed"]


@STUB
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

@STUB
@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_registered_gguf_is_named_by_its_digest_until_the_file_changes(tmp_path):
    weights = tmp_path / "mine.gguf"
    weights.write_bytes(b"GGUF one")
    assert runtime.model_file_id(weights) is None     # a policy check never hashes the whole file
    file_id = runtime.register_model_file(weights)
    assert file_id == "gguf-" + hashlib.sha256(b"GGUF one").hexdigest() == runtime.model_file_id(weights)
    weights.write_bytes(b"GGUF, rewritten")           # another size: changed whatever the clock's granularity
    assert runtime.model_file_id(weights) is None
