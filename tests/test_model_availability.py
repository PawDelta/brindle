"""All provider protocols are mocked; these tests never contact a model provider."""

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
from dataclasses import replace
from unittest.mock import Mock

import pytest

from brindle import model_availability as ma
from brindle.profiles import Profile


def profile(provider="native", model="wanted", **kw):
    return Profile("test", "", provider, "", model=model, **kw)


def checker(catalog, **kw):
    discover = Mock(return_value=catalog)
    return ma.ModelAvailabilityChecker(discover=discover, **kw), discover


def test_native_subscription_credentials_follow_existing_auth_guard():
    check, discover = checker(None)
    result = check.check(profile(env={"CLAUDE_CODE_OAUTH_TOKEN": "secret"}), effective_env={"CLAUDE_CODE_OAUTH_TOKEN": "secret"})
    assert result.status == "unverified"
    assert "API key" in result.explanation
    discover.assert_not_called()




@pytest.mark.parametrize("error", [
    ValueError("secret-token"),
    pytest.param(subprocess.TimeoutExpired(["secret-token"], 1),
                 marks=pytest.mark.variant("failure path: an expired catalog request stays unverified and cannot expose command secrets")),
])
def test_errors_are_unverified_and_do_not_disclose_details(error):
    check = ma.ModelAvailabilityChecker(discover=Mock(side_effect=error))
    result = check.check(profile(model="secret-model", base_url="https://secret-url"), effective_env={})
    assert result.status == "unverified"
    assert "secret" not in repr(result)
    if isinstance(error, (TimeoutError, subprocess.TimeoutExpired)):
        assert "timed out" in result.explanation
    for kw in ({"timeout": 31}, {"ttl": float("inf")}):
        with pytest.raises(ValueError):
            ma.ModelAvailabilityChecker(**kw)


class FakeProcess:
    def __init__(self, output, returncode=0):
        self.stdin = io.BytesIO()
        self.stdout = io.BytesIO(output)
        self.returncode = returncode
        self.killed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def kill(self):
        self.killed = True

    def wait(self, **kw):
        return self.returncode

    def poll(self):
        return self.returncode


def rpc_process(monkeypatch, messages):
    from brindle import providers

    monkeypatch.setattr(providers, "codex_binary", lambda: "/mock/codex")
    proc = FakeProcess(b"\n".join(json.dumps(m).encode() for m in messages) + b"\n")
    popen = Mock(return_value=proc)
    monkeypatch.setattr(ma.subprocess, "Popen", popen)
    return proc, popen


def test_claude_catalog_lists_models_for_subscription_login(monkeypatch):
    from brindle import providers, spawn

    reply = {"type": "control_response", "response": {
        "request_id": "brindle-models", "subtype": "success", "response": {
            "account": {"email": "member@example.test", "organization": "Example",
                        "subscriptionType": "Claude Ultra", "apiProvider": "firstParty"},
            "models": [{"value": "opus", "resolvedModel": "claude-opus-5-6"},
                       {"value": "sonnet", "resolvedModel": "claude-sonnet-5-6"},
                       {"value": "claude-opus-5-5", "resolvedModel": "claude-opus-5-5"}],
        },
    }}
    proc = FakeProcess(json.dumps(reply).encode() + b"\n")
    monkeypatch.setattr(providers, "claude_binary", lambda: "/mock/claude")
    monkeypatch.setattr(spawn, "start", lambda *a, **kw: proc)

    assert ma._claude_catalog(ma.Request("claude")).models == {
        "claude-opus-5-5", "claude-opus-5-6", "claude-sonnet-5-6"}


def test_codex_handshake_hidden_models_notifications_and_pagination(monkeypatch):
    proc, popen = rpc_process(monkeypatch, [
        {"id": 1, "result": {}}, {"method": "notice", "params": {}},
        {"id": 2, "result": {"data": [{"id": "display-id", "model": "one",
                                        "availabilityNux": {"message": "secret provider prose"}}],
                              "nextCursor": "next"}},
        {"id": 3, "result": {"data": [{"model": "wanted", "hidden": True}], "nextCursor": None}},
    ])
    catalog = ma._codex_catalog()
    assert catalog.models == {"one", "wanted"}
    assert catalog.availability_notices == {"one"}
    assert catalog.complete and not catalog.authoritative
    assert ma._selected("missing", catalog).status == "unverified"
    assert ma._selected("wanted", catalog).status == "unverified"
    assert "availability notice" in ma._selected("one", catalog).explanation
    assert "secret" not in repr(catalog)
    assert "secret" not in repr(ma._selected("one", catalog))
    sent = [json.loads(line) for line in proc.stdin.getvalue().splitlines()]
    assert [m["method"] for m in sent] == ["initialize", "initialized", "model/list", "model/list"]
    assert sent[0]["params"]["clientInfo"]["name"] == "brindle_model_discovery"
    assert sent[2]["params"]["includeHidden"] is True
    assert sent[3]["params"]["cursor"] == "next"
    assert popen.call_args.args[0] == ["/mock/codex", "app-server"]
    assert proc.killed


def test_codex_errors_and_eof_clean_up(monkeypatch):
    proc, _ = rpc_process(monkeypatch, [{"id": 1, "error": {"message": "secret"}}])
    with pytest.raises(ma._DiscoveryError):
        ma._codex_catalog()
    assert proc.killed


def test_codex_page_limit_preserves_only_positive_evidence(monkeypatch):
    monkeypatch.setattr(ma, "MAX_PAGES", 2)
    proc, _ = rpc_process(monkeypatch, [{"id": 1, "result": {}}] + [
        {"id": i + 2, "result": {"data": [{"model": "wanted"}], "nextCursor": str(i)}}
        for i in range(2)
    ])
    catalog = ma._codex_catalog()
    assert catalog.models == {"wanted"}
    assert not catalog.complete
    assert proc.killed


def test_codex_repeated_cursor_and_oversized_output_are_not_trusted(monkeypatch):
    messages = [{"id": 1, "result": {}}] + [
        {"id": i + 2, "result": {"data": [], "nextCursor": "same"}}
        for i in range(2)
    ]
    proc, _ = rpc_process(monkeypatch, messages)
    with pytest.raises(ma._DiscoveryError):
        ma._codex_catalog()
    assert proc.killed
    monkeypatch.setattr(ma, "MAX_BYTES", 4)
    proc, _ = rpc_process(monkeypatch, messages)
    with pytest.raises(ma._DiscoveryError):
        ma._codex_catalog()
    assert proc.killed


def test_antigravity_formats_are_advisory():
    catalog = ma._parse_antigravity('[{"id": "gemini-test"}]')
    assert catalog.models == {"gemini-test"} and not catalog.authoritative
    with pytest.raises(ma._DiscoveryError):                      # unrecognized output is not an empty catalog
        ma._parse_antigravity("Please sign in")




def test_antigravity_nonzero_exit_is_not_trusted(monkeypatch):
    from brindle import antigravity, providers

    monkeypatch.setattr(antigravity, "binary", lambda: "/mock/agy")
    monkeypatch.setattr(providers, "_auth_probe", lambda argv, env: (1, "gemini-test\n"))
    providers.agy_account_models({})
    with pytest.raises(ma._DiscoveryError):
        ma._antigravity_catalog(ma.Request("antigravity", env={}, cwd=str(ma.Path.home())))


def test_ollama_native_tags_uses_configured_server_and_never_pulls():
    get = Mock(return_value={"models": [{"name": "wanted:latest"}]})
    request = ma.Request("native", "http://localhost:11434/v1", env={"OLLAMA_HOST": "ignored"})
    catalog = ma._native_catalog(request, 2, get=get)
    assert get.call_args.args == ("http://localhost:11434/api/tags", {"Accept": "application/json"}, 2)
    assert catalog.source == "ollama" and catalog.authoritative
    assert ma._selected("wanted", catalog).status == "available"


def test_native_api_catalogs_and_credentials_are_mocked():
    api, base, url, source = "openai", "https://api.openai.com/v1", "https://api.openai.com/v1/models", "openai"
    get = Mock(return_value={"data": [{"id": "wanted"}]})
    catalog = ma._native_catalog(ma.Request("native", base, api, "KEY", {"KEY": "secret"}), 1, get=get)
    assert catalog.models == {"wanted"}
    assert catalog.source == source
    assert catalog.authoritative == (source != "compatible")
    called_url, headers, timeout = get.call_args.args
    assert called_url == url and timeout == 1
    if api == "anthropic":
        assert headers["x-api-key"] == "secret"
        assert headers["anthropic-version"] == "2023-06-01"
        assert "Authorization" not in headers
    else:
        assert headers["Authorization"] == "Bearer secret"
        assert "x-api-key" not in headers


def test_external_plain_http_catalog_never_sends_credentials():
    get = Mock(return_value={"data": []})
    for api, port, host in [("openai", 1234, "gateway.example.com"), ("anthropic", 11434, "0.0.0.0")]:
        request = ma.Request("native", f"http://{host}:{port}/v1", api, "KEY", {"KEY": "secret"})
        with pytest.raises(ma._DiscoveryError, match="^unsupported$"):
            ma._native_catalog(request, 1, get=get)
    get.assert_not_called()


def test_mocked_anthropic_pagination_is_bounded_and_cursor_is_encoded(monkeypatch):
    get = Mock(side_effect=[
        {"data": [{"id": "one"}], "has_more": True, "last_id": "one&secret"},
        {"data": [{"id": "two"}], "has_more": False},
    ])
    request = ma.Request("native", "https://api.anthropic.com", "anthropic")
    catalog = ma._native_catalog(request, 1, get=get)
    assert catalog.models == {"one", "two"} and catalog.complete
    assert get.call_args.args[0].endswith("?after_id=one%26secret")
    monkeypatch.setattr(ma, "MAX_PAGES", 1)
    get = Mock(return_value={"data": [{"id": "one"}], "has_more": True, "last_id": "one"})
    assert not ma._native_catalog(request, 1, get=get).complete
    assert get.call_count == 1


def test_malformed_catalog_does_not_imply_absence():
    for data in ({"data": None}, {"data": [{"id": 123}]}, {"data": [], "has_more": "yes"}):
        with pytest.raises(ma._DiscoveryError):
            ma._native_catalog(ma.Request("native", "https://api.openai.com/v1"), 1, get=Mock(return_value=data))
    get = Mock(return_value={"data": [], "has_more": True})        # unknown pagination
    catalog = ma._native_catalog(ma.Request("native", "https://api.openai.com/v1"), 1, get=get)
    assert ma._selected("wanted", catalog).status == "unverified"


def test_unsupported_or_missing_native_configuration_never_sends():
    get = Mock()
    for base, api, key_env in [("file:///secret", None, None), ("https://u:p@example.com", None, None),
                               ("https://example.com", "bedrock", None), ("https://example.com", None, "MISSING_KEY")]:
        with pytest.raises(ma._DiscoveryError):
            ma._native_catalog(ma.Request("native", base, api, key_env), 1, get=get)
    get.assert_not_called()


@pytest.mark.parametrize("code,target", [
    pytest.param(302, "http://elsewhere/models",
                 marks=pytest.mark.variant("credential leakage: catalog discovery must refuse a method-changing plaintext redirect")),
    (308, "https://elsewhere/models"),
])
def test_http_is_get_only_and_refuses_redirects(monkeypatch, code, target):
    opener = Mock()
    response = io.BytesIO(b'{"data": []}')
    opener.open.return_value = response
    build = Mock(return_value=opener)
    monkeypatch.setattr(ma.urllib.request, "build_opener", build)
    assert ma._get_json("https://example.com/models", {"Authorization": "secret"}, 2) == {"data": []}
    request = opener.open.call_args.args[0]
    assert request.get_method() == "GET" and request.data is None
    assert opener.open.call_args.kwargs["timeout"] == 2
    redirects = build.call_args.args[0]
    assert redirects.redirect_request(request, None, code, "", {}, target) is None


def test_http_failure_does_not_prove_model_absence_and_output_is_limited(monkeypatch):
    opener = Mock()
    opener.open.side_effect = urllib.error.HTTPError("https://secret", 500, "secret", {}, None)
    monkeypatch.setattr(ma.urllib.request, "build_opener", lambda *args: opener)
    with pytest.raises(ma._DiscoveryError, match="^failed$"):
        ma._get_json("https://example.com", {}, 1)
    monkeypatch.setattr(ma, "MAX_BYTES", 4)
    opener = Mock()
    opener.open.return_value = io.BytesIO(b"12345")
    monkeypatch.setattr(ma.urllib.request, "build_opener", lambda *args: opener)
    with pytest.raises(ma._DiscoveryError):
        ma._get_json("https://example.com", {}, 1)


def test_isolation_wall_timeout_kills_mock_child_group(monkeypatch, tmp_path):
    from types import SimpleNamespace

    real_popen = subprocess.Popen
    children, errors, skipped = [], [], [0.0]
    monkeypatch.setattr(ma, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + skipped[0]))
    # A local Python fixture, never a provider, that never answers. The process it
    # starts has exited by the deadline, leaving a grandchild with no living parent
    # to find it by. Both hold stdout and stderr.
    held = "import sys,threading; print('up', file=sys.stderr, flush=True); threading.Event().wait(30)"
    middle = f"import subprocess,sys; subprocess.Popen([sys.executable, '-c', {held!r}], stdout=sys.stdout, stderr=sys.stderr)"
    script = (f"import subprocess,sys,threading; subprocess.run([sys.executable, '-c', {middle!r}], "
              "stdout=sys.stdout, stderr=sys.stderr); threading.Event().wait(30)")

    def fake_worker(argv, **kw):
        proc = real_popen([sys.executable, "-c", script], **{**kw, "stderr": subprocess.PIPE})
        children.append(proc)
        errors.append(proc.stderr)
        proc.stderr = None      # ours to read after discovery closes the rest
        write = proc.stdin.write

        # Discovery has let the helper run once it writes to it: when the whole
        # tree is up, bring the deadline to 50 ms from now.
        def written(data):
            n = write(data)
            assert errors[0].readline().strip() == b"up"
            skipped[0] = budget - 0.05
            return n

        proc.stdin.write = written
        return proc

    budget = 20.0
    monkeypatch.setattr(ma.subprocess, "Popen", fake_worker)
    check = ma.ModelAvailabilityChecker(timeout=budget)
    started = time.monotonic()
    result = check.check(profile(), effective_env=dict(os.environ), cwd=str(tmp_path))
    assert result.status == "unverified" and "timed out" in result.explanation
    assert children[0].poll() is not None
    with errors[0] as pipe:
        assert pipe.read() == b""       # ends only once every holder has ended
    assert time.monotonic() - started < budget / 2


def test_isolated_helper_passes_exact_env_and_safe_payload(monkeypatch, tmp_path):
    real_popen = subprocess.Popen
    seen = []

    def fake_worker(argv, **kw):
        seen.append((argv, kw))
        script = ('import json,os,sys; p=json.load(sys.stdin); '
                  'assert os.environ["KEY"] == "secret"; '
                  'assert "PARENT_KEY" not in os.environ; '
                  'assert p["provider"] == "native"; '
                  'print(json.dumps({"models":["wanted"],"source":"openai",'
                  '"complete":True,"authoritative":True}))')
        return real_popen([sys.executable, "-c", script], **kw)

    monkeypatch.setenv("PARENT_KEY", "secret")
    monkeypatch.setattr(ma.subprocess, "Popen", fake_worker)
    # From the signed app (#605): the app's launcher, never the bundle's python.
    from brindle import app_install
    monkeypatch.setattr(app_install, "launcher", lambda: str(tmp_path / "app-launcher"))
    check = ma.ModelAvailabilityChecker()
    assert check.check(profile(), effective_env={"KEY": "secret"}, cwd=str(tmp_path)).status == "available"
    argv, kw = seen[0]
    assert argv[0] == str(tmp_path / "app-launcher")
    assert "secret" not in repr(argv)
    assert kw["env"] == {"KEY": "secret"}
    assert kw["start_new_session"] is True
    assert kw["stderr"] == subprocess.DEVNULL


def test_isolation_caps_output_from_mock_child(monkeypatch, tmp_path):
    real_popen = subprocess.Popen
    children = []
    monkeypatch.setattr(ma, "MAX_BYTES", 100)

    def fake_worker(argv, **kw):
        proc = real_popen([sys.executable, "-c", "print('x' * 1000)"], **kw)
        children.append(proc)
        return proc

    monkeypatch.setattr(ma.subprocess, "Popen", fake_worker)
    result = ma.ModelAvailabilityChecker().check(profile(), effective_env={}, cwd=str(tmp_path))
    assert result.status == "unverified"
    assert children[0].poll() is not None


def test_real_helper_entry_point_with_no_endpoint_cannot_contact_providers(tmp_path):
    result = ma.ModelAvailabilityChecker().check(profile(), effective_env={}, cwd=str(tmp_path))
    assert result.status == "unverified"
    assert "No supported read-only catalog" in result.explanation


BUDGET = 0.2    # seconds of discovery, against a request with 50


class _Clock:
    """A monotonic clock that moves only when a wait for room says it waited."""

    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


class _AdvancingCondition:
    """spawn's condition variable: a wait advances the clock instead of blocking."""

    def __init__(self, clock):
        self.clock = clock

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def wait(self, seconds):
        self.clock.now += seconds
        return False

    def notify_all(self):
        pass


def test_a_saturated_machine_spends_the_discovery_budget_not_the_request_deadline(monkeypatch, tmp_path):
    from types import SimpleNamespace

    from brindle import spawn

    clock = _Clock()
    monkeypatch.setattr(spawn, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(ma, "time", SimpleNamespace(monotonic=clock.monotonic))
    monkeypatch.setattr(spawn, "_cond", _AdvancingCondition(clock))
    monkeypatch.setattr(spawn, "_gated", True)       # no room: load far above the cores
    monkeypatch.setattr(spawn, "_cores", lambda: 4)
    monkeypatch.setattr(spawn, "_load", lambda: 9.0)
    monkeypatch.setattr(spawn, "_running", 1)
    popen = Mock()
    monkeypatch.setattr(ma.subprocess, "Popen", popen)
    check = ma.ModelAvailabilityChecker(timeout=BUDGET)
    # Work that waits for room (spawn.waits_for_room) spends the discovery budget, not the deadline.
    with spawn.waits_for_room(), spawn.deadline(50):
        result = check.check(profile(), effective_env={}, cwd=str(tmp_path))
    assert result.status == "unverified" and "timed out" in result.explanation
    # Refused at its own budget, not the request's 50 seconds, and no helper started.
    assert BUDGET <= clock.now - 1000.0 < BUDGET + spawn.POLL
    popen.assert_not_called()


def test_unsupported_platform_never_launches(monkeypatch):
    monkeypatch.setattr(ma.sys, "platform", "freebsd15")
    popen = Mock()
    monkeypatch.setattr(ma.subprocess, "Popen", popen)
    result = ma.ModelAvailabilityChecker().check(profile(), effective_env={})
    assert result.status == "unverified" and result.explanation == ma._FAILURES["platform"]
    popen.assert_not_called()


def test_worker_serializes_only_safe_errors(monkeypatch):
    args = {"provider": "native", "base_url": "https://secret", "api": None,
            "api_key_env": None, "timeout": 1}
    monkeypatch.setattr(ma.sys, "stdin", Mock(buffer=io.BytesIO(json.dumps(args).encode())))
    out = io.StringIO()
    monkeypatch.setattr(ma.sys, "stdout", out)
    monkeypatch.setattr(ma, "_native_catalog", Mock(side_effect=RuntimeError("secret")))
    ma._worker()
    assert json.loads(out.getvalue()) == {"error": "failed"}


def test_worker_preserves_codex_notice_metadata_without_provider_prose(monkeypatch):
    args = {"provider": "codex", "base_url": None, "api": None,
            "api_key_env": None, "timeout": 1}
    monkeypatch.setattr(ma.sys, "stdin", Mock(buffer=io.BytesIO(json.dumps(args).encode())))
    out = io.StringIO()
    monkeypatch.setattr(ma.sys, "stdout", out)
    catalog = ma.Catalog(frozenset({"wanted"}), "codex", availability_notices=frozenset({"wanted"}))
    monkeypatch.setattr(ma, "_codex_catalog", Mock(return_value=catalog))
    ma._worker()
    assert json.loads(out.getvalue())["availability_notices"] == ["wanted"]


@pytest.mark.variant("credential isolation: model discovery uses the managed model and the fully scrubbed pane environment")
def test_provisioning_checks_managed_model_and_exact_pane_environment(db, repo, monkeypatch):
    from brindle import agents, guardrails, keystore, secrets, tmux, workspaces
    from brindle.pro import managed_models

    ws = workspaces.adopt_root(db, str(repo))
    p = profile("codex", env={"OPENAI_API_KEY": "profile-key", "CUSTOM": "profile-value"},
                auth="subscription", env_allow=["CUSTOM"])
    monkeypatch.setattr(agents, "load_profile", lambda *a: p)
    monkeypatch.setattr(guardrails, "effective", lambda p: p)
    # a stored key is one of the provider's credentials (pane_keys only hands those out)
    monkeypatch.setattr(secrets, "agent_credentials", lambda *a: frozenset({"OPENAI_API_KEY", "STORED_KEY"}))
    monkeypatch.setattr(keystore, "pane_keys", lambda *a: {"STORED_KEY": "stored"})
    monkeypatch.setattr(tmux, "inherited_env", lambda *a: {
        "HOME": "/effective-home", "CODEX_HOME": "/effective-account",
        "OPENAI_API_KEY": "server-key", "CUSTOM": "server-value", "DENIED": "no"})
    monkeypatch.setattr(managed_models, "refusal", lambda *a: None)
    monkeypatch.setattr(managed_models, "apply_profile", lambda m, p: replace(p, model="managed-model"))
    monkeypatch.setattr(managed_models, "agent_env", lambda *a: {"CUSTOM": "managed-value"})
    monkeypatch.setattr(managed_models, "org_key_env", lambda *a: {"OPENAI_API_KEY": "org-key"})
    m = managed_models.Managed("org", None, True)
    seen = []

    def discover(request, timeout):
        seen.append(request)
        return ma.Catalog(frozenset({"managed-model"}), "codex")

    check = Mock(wraps=ma.ModelAvailabilityChecker(discover=discover))
    monkeypatch.setattr(agents, "_model_checker", check)
    assert agents.model_problem("test", ws, m=m) is None
    request = seen[0]
    assert check.check.call_args.args[0].model == "managed-model"
    assert request.cwd == ws.path
    assert request.env["CUSTOM"] == "managed-value"
    assert request.env["OPENAI_API_KEY"] == "org-key"  # org exemptions survive subscription/deny
    assert request.env["CODEX_HOME"] == "/effective-account"
    assert "DENIED" not in request.env
    assert request.env["STORED_KEY"] == "stored"


@pytest.mark.variant("credential isolation: subscription catalog discovery cannot receive profile or inherited API keys")
def test_subscription_excludes_personal_keys_from_catalog(db, repo, monkeypatch):
    from brindle import agents, keystore, tmux, workspaces
    p = profile("codex", auth="subscription", env={"OPENAI_API_KEY": "profile-secret"})
    monkeypatch.setattr(agents, "load_profile", lambda *a: p)
    monkeypatch.setattr(keystore, "pane_keys", lambda *a: {})
    monkeypatch.setattr(tmux, "inherited_env", lambda *a: {"OPENAI_API_KEY": "parent-secret"})
    check, discover = checker(ma.Catalog(frozenset({"wanted"}), "codex"))
    monkeypatch.setattr(agents, "_model_checker", check)
    assert agents.model_problem("test", workspaces.adopt_root(db, str(repo))) is None
    assert "OPENAI_API_KEY" not in discover.call_args.args[0].env


def test_existing_tmux_environment_excludes_launcher_only_credentials_and_account(db, repo, monkeypatch):
    from brindle import agents, tmux, workspaces
    monkeypatch.setenv("OPENAI_API_KEY", "launcher-key")
    monkeypatch.setenv("CODEX_HOME", "/launcher-account")
    server, session = tmux._env_scopes("brindle_proj_root")     # psmux's global one names the session too
    snapshots = {server: "HOME=/server-home\nCODEX_HOME=/server-account\n", session: "CUSTOM=session\n"}
    def show(*args, **k):       # both scopes may be asked in one chain (cmd ; cmd)
        scopes = " ".join(args).split(" ; ")
        out = "".join(snapshots.get(tuple(s.split()[1:]), "") for s in scopes)
        return subprocess.CompletedProcess([], 0, out, "")

    monkeypatch.setattr(tmux, "_tmux", show)
    env = tmux.inherited_env("brindle_proj_root")
    assert "OPENAI_API_KEY" not in env and env["CODEX_HOME"] == "/server-account"
    p = profile("codex", env={"CUSTOM": "explicit"})
    monkeypatch.setattr(agents, "load_profile", lambda *a: p)
    check, discover = checker(ma.Catalog(frozenset({"wanted"}), "codex"))
    monkeypatch.setattr(agents, "_model_checker", check)
    assert agents.model_problem("test", workspaces.adopt_root(db, str(repo))) is None
    request = discover.call_args.args[0]
    assert "OPENAI_API_KEY" not in request.env and request.env["CODEX_HOME"] == "/server-account"
    assert request.env["CUSTOM"] == "explicit"
    from brindle import launch_health, model_access
    model_access.refuse("test", model_access.LAUNCH_AUTH, repo_root=str(repo),
                        fp=launch_health.fingerprint(p, request.env))
    monkeypatch.setenv("OPENAI_API_KEY", "different-launcher-key")
    monkeypatch.setenv("CODEX_HOME", "/different-launcher-account")
    assert "authentication" in agents.model_problem("test", workspaces.adopt_root(db, str(repo))).lower()


def test_provisioning_cache_preserves_catalog_identity(tmp_path):
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    env = {"HOME": str(tmp_path), "OPENAI_API_KEY": "first", "CUSTOM_ACCOUNT": "one", "BRINDLE_AGENT_ID": "preview"}
    p = profile("codex", api_key_env="OPENAI_API_KEY")
    check, discover = checker(ma.Catalog(frozenset({"wanted"}), "codex"))
    check.check(p, effective_env=env, cwd=str(first), account_identity="revision-one",
                catalog_context=ma.provisioning_context(p.provider, str(first), env))
    other = {**env, "BRINDLE_AGENT_ID": "worker"}
    (second / ".codex").mkdir()
    (second / ".codex" / "config.toml").write_text('model_provider = "other"')
    check.check(p, effective_env=other, cwd=str(second), account_identity="revision-one",
                catalog_context=ma.provisioning_context(p.provider, str(second), other))
    assert discover.call_count == 2
    assert discover.call_args.args[0].env == other  # normalized cache identity never alters discovery env


@pytest.mark.variant("identity: launch cooldown lookup must use the effective provider rather than the saved provider")
def test_launch_provider_override_uses_same_cooldown_as_preflight(db, repo, monkeypatch):
    from brindle import agents, workspaces, launch_health, model_access
    from brindle.db import Agent
    ws = workspaces.adopt_root(db, str(repo))
    p = profile("claude")
    a = Agent("worker", ws.id, "test", "codex", "boss", "assign", "processing", "%w", None, 100,
              task="real task")
    db.add_agent(a)
    monkeypatch.setattr(agents, "load_profile", lambda *a: p)
    monkeypatch.setattr(agents, "_effective_window_env", lambda *a: {"HOME": str(repo)})
    agents._prepare_launch_health(db, a, ws, p)
    fp = db.conn.execute("SELECT fingerprint FROM launch_health WHERE agent_id=?", (a.id,)).fetchone()[0]
    model_access.refuse("test", launch_health.AUTH, fp=fp)
    assert "authentication" in agents.model_problem("test", ws, agent=a)


def test_codex_config_identity_retains_provider_and_auth_changes(tmp_path):
    from brindle import launch_health
    config = tmp_path / "config.toml"
    config.write_text('model_provider = "company"\n')
    env = {"CODEX_HOME": str(tmp_path)}
    before = launch_health.fingerprint(profile("codex"), env)
    config.write_text('invalid TOML [')
    assert launch_health.fingerprint(profile("codex"), env) != before




@pytest.mark.parametrize("status,env,refusal,route,outcome", [
    ("unavailable", {"CLAUDE_CODE_USE_BEDROCK": "1"}, None, "bedrock", "model_unavailable"),
    ("available", {"ANTHROPIC_API_KEY": "k"}, "a personal key", "console", "policy_refused"),
])
def test_launch_gates_count_toward_route_health(db, repo, monkeypatch, status, env, refusal, route, outcome):
    from brindle import agents, workspaces
    from brindle.pro import managed_models, route_health
    p = profile("claude", model="claude-opus-5-5")
    ws = workspaces.adopt_root(db, str(repo))
    monkeypatch.setattr(agents, "load_profile", lambda *a: p)
    monkeypatch.setattr(agents, "_effective_window_env", lambda *a: env)
    monkeypatch.setattr(agents, "_model_checker", Mock(check=Mock(return_value=ma.Availability(status, "why"))))
    monkeypatch.setattr(managed_models, "refusal", lambda *a: refusal)
    monkeypatch.setattr(managed_models, "agent_env", lambda *a: env)
    monkeypatch.setattr(route_health, "reporting", lambda: True)
    route_health.reset()
    assert agents.model_problem("test", ws, m=managed_models.Managed("org", None, False))
    assert route_health.pending() == {(ws.repo_root, "claude", route, "claude-opus-5-5", outcome): 1}
    route_health.reset()


def test_cache_expires_is_bounded_and_can_be_cleared():
    now = [10.0]
    check, discover = checker(ma.Catalog(frozenset({"wanted"}), "openai"), clock=lambda: now[0])
    for _ in range(2):
        check.check(profile(), effective_env={"KEY": "secret"})
    assert discover.call_count == 1
    now[0] += ma.CACHE_TTL
    check.check(profile(), effective_env={"KEY": "secret"})
    assert discover.call_count == 2
    check.clear()
    check.check(profile(), effective_env={"KEY": "secret"})
    assert discover.call_count == 3
    for i in range(140):
        check.check(profile(), effective_env={"KEY": str(i)})
    assert len(check._cache) == 128
    assert all(isinstance(k, bytes) and len(k) == 32 for k in check._cache)
    assert "secret" not in repr(check._cache)


def test_in_flight_follower_honors_shorter_discovery_budget():
    import threading

    started, release = threading.Event(), threading.Event()
    calls = []

    def discover(request, budget):
        calls.append(budget)
        started.set()
        assert release.wait(5)
        return ma.Catalog(frozenset({"wanted"}), "openai", complete=True, authoritative=True)

    check = ma.ModelAvailabilityChecker(discover=discover)
    leader_out = []
    follower_out = []
    short_budget = 0.02

    leader = threading.Thread(
        target=lambda: leader_out.append(check.check(profile(), effective_env={"KEY": "k"})),
        daemon=True,
    )
    follower = threading.Thread(
        target=lambda: follower_out.append(check.check(profile(), effective_env={"KEY": "k"}, timeout=short_budget)),
        daemon=True,
    )
    leader.start()
    try:
        assert started.wait(5)
        follower.start()
        follower.join(2)
        assert not follower.is_alive()
        assert len(follower_out) == 1
        assert follower_out[0].status == "unverified" and "timed out" in follower_out[0].explanation
        assert leader.is_alive()
        release.set()
        leader.join(5)
    finally:
        release.set()
        leader.join(5)
        follower.join(5)

    assert len(calls) == 1
    assert len(leader_out) == 1 and leader_out[0].status == "available"
    assert check.check(profile(), effective_env={"KEY": "k"}).status == "available"
    assert len(calls) == 1
