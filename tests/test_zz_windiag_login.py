"""TEMPORARY Windows diagnostics (company login); removed before the branch is reported."""

import json

from test_company_login import aws_config, current_org, hook  # noqa: F401 - fixture
from test_company_login import test_federated_routes_set_their_hook_and_run_no_cloud_cli as _fed


def test_diag_federated(aws_config, hook, monkeypatch):  # noqa: F811
    from brindle import company_login
    said = []
    real = company_login.apply
    monkeypatch.setattr(company_login, "apply", lambda org, setup, say, *a, **k: real(
        org, setup, lambda line: (said.append(line), say(line)), *a, **k))
    try:
        _fed("bedrock", {"AWS_PROFILE": "brindle-acme"}, aws_config, hook, monkeypatch)
        r = "passed"
    except BaseException as e:  # noqa: BLE001
        r = f"{type(e).__name__}: {str(e)[:300]}"
    assert False, json.dumps([r, said])
