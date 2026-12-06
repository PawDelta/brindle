"""TEMPORARY Windows diagnostics; removed before the branch is reported."""

import json
import os
import socket
import sys

from brindle import private_file, secrets, tmux
from test_company_login import aws_config, current_org, hook  # noqa: F401 - fixture
from test_company_login import test_federated_routes_set_their_hook_and_run_no_cloud_cli as _fed


def test_diag_acls(tmp_path):
    out = {}
    for p in (sys.executable, os.path.dirname(sys.executable), os.path.realpath(sys.executable),
              os.path.dirname(os.path.realpath(sys.executable)), str(tmp_path)):
        try:
            acl = private_file._windows_acl(p)
            out[p] = [acl.owner, acl.user, [list(e) for e in acl.entries], private_file.other_writers(p)]
        except Exception as e:  # noqa: BLE001
            out[p] = f"{type(e).__name__}: {e}"
    assert False, json.dumps(out)


def test_diag_federated(aws_config, hook, monkeypatch):  # noqa: F811
    from brindle import cloud_credential, company_login
    said = []
    real = company_login.apply
    monkeypatch.setattr(company_login, "apply", lambda org, setup, say, *a, **k: real(
        org, setup, lambda line: (said.append(line), say(line)), *a, **k))
    try:
        _fed("bedrock", {"AWS_PROFILE": "brindle-acme"}, aws_config, hook, monkeypatch)
        r = "passed"
    except BaseException as e:  # noqa: BLE001
        r = f"{type(e).__name__}: {str(e)[:300]}"
    try:
        argv = cloud_credential.hook_argv()
    except Exception as e:  # noqa: BLE001
        argv = f"{type(e).__name__}: {e}"
    assert False, json.dumps([r, said, sys.argv, argv])


def test_diag_enforce_pane(tmp_path, monkeypatch):
    ws_session = "brindle_diag"
    tmux.ensure_session(ws_session, str(tmp_path), {})
    unset = secrets.pane_unset(tmux.inherited_names(ws_session), keep=(), allow=None, deny=(),
                               agent_env=(), enforce=True)
    with socket.create_server(("127.0.0.1", 0)) as server:
        server.settimeout(15)
        pane = tmux.new_window(ws_session, "p", str(tmp_path),
                               [sys.executable, "-c", "import json, os, socket, sys; socket.create_connection("
                                "('127.0.0.1', int(sys.argv[1]))).sendall(json.dumps(dict(os.environ)).encode())",
                                str(server.getsockname()[1])], {}, enforce=True)
        try:
            conn, _ = server.accept()
            got = "connected"
        except OSError as e:
            got = repr(e)
    screen = tmux._tmux("capture-pane", "-p", "-t", pane, check=False).stdout
    assert False, json.dumps([got, sorted(unset), screen[-3000:]])
