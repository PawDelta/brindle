"""brindle.native.local_models: what the desktop app's local model routes call."""

import errno
import hashlib
import http.client
import io
import json
import os
import sys
import time
import urllib.error
from types import SimpleNamespace
from urllib.parse import urlencode

import pytest

from brindle import airgap, cascade, config, doctor, local_setup, model_availability, profiles, tmux, worker_models
from brindle.db import Agent, Workspace
from brindle.native import client, local_models, manage, runner, runtime, serve
from brindle.pro import managed_models, team_policy
from brindle.service.errors import ServiceError

SERVER = "http://127.0.0.1:8080"


def refused(call, *args, **kw) -> str:
    with pytest.raises(ServiceError) as caught:
        call(*args, **kw)
    return caught.value.code


@pytest.fixture
def machine(monkeypatch):
    """A Mac the preferred model fits, with no setup or removal under way."""
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_models, "_job", None)
    monkeypatch.setattr(local_models, "_removal", None)


@pytest.fixture
def asked(monkeypatch):
    """Discovery against fake servers: Ollama, and one at any other port but LM Studio's."""
    requests = []

    def get(url, headers, timeout):
        requests.append((url, headers))
        if ":1234/" in url:
            raise OSError("connection refused")
        if url.endswith("/api/tags"):
            return {"models": [{"name": "qwen3-coder:30b"}]}
        return {"data": [{"id": "b"}, {"id": "a"}]}

    monkeypatch.setattr(local_models, "_CHECKER", model_availability.ModelAvailabilityChecker(
        discover=lambda request, wait: model_availability._native_catalog(request, wait, get=get), ttl=0))
    return requests


# -- a server the person runs ------------------------------------------------------


def test_finds_servers_and_sends_no_key(asked, monkeypatch):
    from brindle.daemon.routes_local_models import saved_servers

    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    found = {server.name: server for server in local_models.find_servers()}
    assert found["Ollama"].models == ("qwen3-coder:30b",) and found["llama.cpp"].models == ("a", "b")
    assert found["LM Studio"].models == () and found["LM Studio"].problem
    assert local_models.check_server("localhost:9000/").base_url == "http://localhost:9000/v1"
    assert len(asked) == 4 and "secret" not in str(asked)
    access = team_policy.Access(org_id="org", allowed_providers=("ollama",), allowed_models=("b",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    kept = local_models.save_server(SERVER)
    assert kept.models == ("b",) and not kept.blocked_by_org
    name, _ = local_models._profile(kept.base_url, "b")
    access = team_policy.Access(org_id="org", allowed_profiles=(name,))
    assert local_models.check_server(SERVER).models == ("b",)
    saved = local_models.save_model(SERVER, "b", [])
    assert local_models.saved_models() == [saved]
    access = team_policy.Access(org_id="org", allowed_providers=("brindle-local",))
    [kept] = saved_servers(None, {}, {})["servers"]
    assert kept["blocked_by_org"] and kept["base_url"] == SERVER + "/v1"
    assert local_models.saved_models()[0].refused
    assert refused(local_models.try_tool_call, SERVER, "b") == "policy"


@pytest.mark.variant("a managed gateway must refuse an explicit Ollama endpoint even when all provider kinds are allowed")
def test_managed_gateway_refuses_explicit_saved_server_profiles(repo, monkeypatch):
    endpoint = "http://localhost:11434/v1"
    root = str(repo)
    saved = local_models.save_model(endpoint, "existing", ["light"], repo_root=root)
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1"), False)
    access = team_policy.Access(org_id="org", managed=managed)
    monkeypatch.setattr(team_policy, "access", lambda root: access)

    assert local_models.saved_models(root)[0].refused
    assert refused(local_models.try_tool_call, endpoint, saved.model, repo_root=root) == "policy"
    assert refused(local_models.save_model, endpoint, "new", ["medium"], repo_root=root) == "policy"
    updated = local_models.save_model(endpoint, saved.model, [], repo_root=root)
    assert updated.refused and updated.sizes == ()
    local_models.forget_model(saved.profile, root)
    assert not local_models.saved_models(root)


@pytest.mark.parametrize("url, code", [
    ("http://me:secret@127.0.0.1:8080", "invalid_url"),
    ("http://192.168.1.5:8080", "insecure_server"),
    ("https://models.example.com", "confirm_server"),
    ("http://localhost:11535", "managed_server"),
])
def test_refuses_a_server_before_asking_it(asked, url, code):
    for call in (local_models.check_server, lambda u: local_models.try_tool_call(u, "a"),
                 lambda u: local_models.save_model(u, "a", ["light"])):
        assert refused(call, url) == code
    assert not asked and not local_models.saved_models()


@pytest.mark.variant("a yes for another machine must not get past the air gap")
def test_another_machine_needs_a_yes_and_no_air_gap(asked, monkeypatch):
    url = "https://models.example.com"
    assert local_models.check_server(url, confirmed=True).models == ("a", "b")

    def guard(*args):
        raise airgap.AirGapError("air-gapped")

    monkeypatch.setattr(airgap, "guard", guard)
    assert refused(local_models.check_server, url, confirmed=True) == "airgap"
    assert len(asked) == 1


def _reply(**message):
    return json.dumps({"choices": [{"message": {"role": "assistant", **message}, "finish_reason": "stop"}]}).encode()


def _call(arguments):
    return _reply(tool_calls=[{"id": "1", "function": {"name": "add_numbers", "arguments": json.dumps(arguments)}}])


@pytest.mark.parametrize("answer, code", [
    (_call({"a": 2, "b": "3"}), ""),
    pytest.param(_reply(content="5"), "no_tool_call",
                 marks=pytest.mark.variant("a model that answers in text must not pass as able to do tasks")),
    (401, "key_required"),
    (500, "failed"),
    (b"[]", "failed"),
], ids=["call", "text", "key", "error", "not a model server"])
def test_tool_call(monkeypatch, answer, code):
    monkeypatch.setenv("OPENAI_API_KEY", "secret")
    monkeypatch.setattr(client.Client, "_ollama_kind", lambda self: False)
    sent = []

    def open_url(request, **kw):
        sent.append(request)
        if isinstance(answer, int):
            raise urllib.error.HTTPError(request.full_url, answer, "no", {}, io.BytesIO(b"private detail"))
        return io.BytesIO(answer)

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    result = local_models.try_tool_call(SERVER, "a")
    assert (result.ok, result.code) == (not code, code)
    request, = sent
    assert not request.has_header("Authorization") and "private" not in result.reason


def _answers(what):
    """An opener for discovery's real request: what listens at the port."""
    def open_url(request, **kw):
        if what is None:
            raise urllib.error.URLError(ConnectionRefusedError())
        if isinstance(what, int):
            raise urllib.error.HTTPError(request.full_url, what, "no", {}, io.BytesIO())
        return io.BytesIO(what)

    return lambda *handlers: SimpleNamespace(open=open_url)


@pytest.mark.parametrize("what, code", [
    (None, "unreachable"),
    (b"<html>a web page</html>", "unusable"),
    pytest.param(401, "key_required", marks=pytest.mark.variant("a refused key is not reported as a broken server")),
])
def test_tells_apart_why_a_server_cannot_be_used_and_whether_it_is_installed(monkeypatch, what, code):
    monkeypatch.setattr(model_availability.urllib.request, "build_opener", _answers(what))
    monkeypatch.setattr(local_models, "_CHECKER", model_availability.ModelAvailabilityChecker(
        discover=model_availability._native_catalog, ttl=0))
    monkeypatch.setattr(local_models.providers, "which_cli", lambda name: "/bin/x" if name == "llama-server" else None)
    monkeypatch.setattr(local_models, "_places", lambda name: [])
    found = {server.name: (server.code, server.installed) for server in local_models.find_servers()}
    assert found == {"Ollama": (code, False), "llama.cpp": (code, True),
                     "LM Studio": (code, False if sys.platform in ("darwin", "win32") else None)}
    assert local_models.check_server("http://localhost:8000/v1").code == code
    # A place that can't be looked into says nothing either way.
    monkeypatch.setattr(local_models, "_places", lambda name: [os.path.abspath("locked")])
    stat = os.stat

    def locked(path, *args, **kw):
        if str(path).endswith("locked"):
            raise PermissionError(path)
        return stat(path, *args, **kw)

    with monkeypatch.context() as denied:
        denied.setattr(local_models.os, "stat", locked)
        assert local_models._installed("Ollama") is None


def test_the_app_reaches_it_through_the_daemons_routes(asked, machine, repo, monkeypatch):
    from test_daemon_actions import _send

    restricted = team_policy.Access(allowed_models=("b",))
    monkeypatch.setattr(team_policy, "access", lambda root: restricted if root == str(repo) else team_policy.Access())
    query = urlencode({"repo": str(repo)})
    code, found = _send("GET", f"/v1/local-models/servers?{query}")
    assert code == 200
    assert next(server for server in found["servers"] if server["name"] == "llama.cpp")["models"] == ["b"]
    code, out = _send("POST", "/v1/local-models/saved-servers", {"url": "http://127.0.0.1:9000", "repo": str(repo)})
    assert code == 200 and out["models"] == ["b"], out
    assert _send("GET", f"/v1/local-models/saved-servers?{query}")[1]["servers"] == [out]
    assert _send("GET", "/v1/local-models/saved-servers")[1]["servers"][0]["models"] == ["a", "b"]
    code, out = _send("GET", "/v1/local-models/runtime")
    assert code == 200 and out["offer"]["model"] == runtime.PREFERRED_MODEL and out["refusal"] is None, out
    # A refusal keeps its code and status, and only a real true confirms another machine.
    code, out = _send("POST", "/v1/local-models/runtime/job/gone/cancel")
    assert (code, out["error"]["code"]) == (409, "changed")
    remote = {"url": "https://models.example.com", "confirmed": "false"}
    assert _send("POST", "/v1/local-models/servers/check", remote)[0] == 400


@pytest.mark.parametrize("save_allowed", [
    True,
    pytest.param(False, marks=pytest.mark.variant("an unsaved model uses its generated profile for tool-test admission")),
])
def test_daemon_tool_test_checks_the_saved_profile(repo, monkeypatch, save_allowed):
    from brindle.daemon import routes_actions
    from test_daemon_actions import _send

    root = str(repo)
    allowed, _ = local_models._profile(SERVER + "/v1", "a")
    if save_allowed:
        local_models.save_model(SERVER, "a", ["light"], repo_root=root)
    local_models.save_model(SERVER, "b", ["medium"], repo_root=root)
    if save_allowed:
        read_exact = profiles._read_exact
        monkeypatch.setattr(profiles, "_read_exact", lambda name, *args, **kwargs:
                            None if name == "dev.qwen3-coder" else read_exact(name, *args, **kwargs))
    access = team_policy.Access(org_id="org", allowed_profiles=(allowed,),
                                allowed_providers=("ollama",), allowed_models=("a", "b", "unsaved"))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(routes_actions, "_spawn", lambda work: work())
    events = []
    monkeypatch.setattr(routes_actions.bus, "publish", lambda db, kind, **fields: events.append((kind, fields)))
    calls = []

    def complete(self, *args):
        calls.append(self.endpoint.model)
        return client.Reply(text="", tool_calls=[client.ToolCall("1", "add_numbers", {"a": 2, "b": 3})],
                            stop_reason="tool_calls")

    monkeypatch.setattr(client.Client, "complete", complete)
    for model in ("a", "b", "unsaved"):
        _send("POST", "/v1/local-models/servers/tool-test",
              {"url": SERVER.removesuffix("/v1"), "model": model, "repo": root, "profile": allowed})
    assert calls == ([] if save_allowed else ["a"])
    first = ("job.failed", "policy") if save_allowed else ("job.done", True)
    assert [(kind, fields.get("result", {}).get("ok") or fields["error"]["code"])
            for kind, fields in events] == [first, ("job.failed", "policy"), ("job.failed", "policy")]


@pytest.mark.variant("the managed endpoint mismatch must refuse an unsaved model whose kind and model are allowed")
def test_daemon_tool_test_refuses_unsaved_model_outside_gateway(repo, monkeypatch):
    from brindle.daemon import routes_actions
    from test_daemon_actions import _send

    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1"), False)
    access = team_policy.Access(org_id="org", managed=managed, allowed_providers=("hosted-api",),
                                allowed_models=("unsaved",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(routes_actions, "_spawn", lambda work: work())
    events = []
    monkeypatch.setattr(routes_actions.bus, "publish", lambda db, kind, **fields: events.append((kind, fields)))
    calls = []

    def complete(self, *args):
        calls.append(self.endpoint)
        return client.Reply(text="5", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr(client.Client, "complete", complete)

    status, _ = _send("POST", "/v1/local-models/servers/tool-test",
                      {"url": SERVER, "model": "unsaved", "repo": str(repo)})
    assert status == 202
    [(kind, fields)] = events
    assert (kind, fields.get("error", {}).get("code"), calls) == ("job.failed", "policy", [])


@pytest.mark.parametrize("saved", [
    pytest.param(False, id="unsaved", marks=pytest.mark.variant(
        "an unsaved gateway model must be checked against the gateway's effective model")),
    pytest.param(True, id="saved", marks=pytest.mark.variant(
        "a saved gateway model must not be tested after its routing profile is remapped")),
])
def test_daemon_tool_test_refuses_gateway_model_substitution(repo, monkeypatch, saved):
    from brindle.daemon import routes_actions
    from test_daemon_actions import _send

    endpoint = "https://gateway.example/v1"
    if saved:
        local_models.save_model(endpoint, "requested", [], confirmed=True, repo_root=str(repo))
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint=endpoint, model_ids=("effective",)), False)
    access = team_policy.Access(org_id="org", managed=managed)
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(routes_actions, "_spawn", lambda work: work())
    events = []
    monkeypatch.setattr(routes_actions.bus, "publish", lambda db, kind, **fields: events.append((kind, fields)))
    calls = []

    def complete(self, *args):
        calls.append(self.endpoint)
        return client.Reply(text="5", tool_calls=[], stop_reason="stop")

    monkeypatch.setattr(client.Client, "complete", complete)
    status, _ = _send("POST", "/v1/local-models/servers/tool-test",
                      {"url": endpoint, "model": "requested", "repo": str(repo), "confirmed": True})
    assert status == 202
    [(kind, fields)] = events
    assert (kind, fields.get("error", {}).get("code"), calls) == ("job.failed", "policy", [])
    assert all(model in str(fields["error"]) for model in ("requested", "effective"))


@pytest.mark.parametrize("policy", [
    pytest.param("provider-kind", marks=pytest.mark.variant(
        "the save route must reject a blocked provider kind before discovery or persistence")),
    pytest.param("managed-endpoint", marks=pytest.mark.variant(
        "the save route must reject an endpoint outside the managed gateway before discovery or persistence")),
    pytest.param("unreadable", marks=pytest.mark.variant(
        "an unreadable policy supplies neither a provider list nor a managed route")),
])
def test_daemon_save_server_checks_policy_before_discovery(asked, repo, monkeypatch, policy):
    from test_daemon_actions import _send

    route = "/v1/local-models/saved-servers"
    assert _send("POST", route, {"url": "http://localhost:9000", "repo": str(repo)})[0] == 200
    before = config.user_settings()["local_model_servers"]
    asked.clear()
    if policy == "managed-endpoint":
        managed = managed_models.Managed("org", team_policy.ProviderConfig(
            "openai-compatible", endpoint="https://gateway.example/v1"), False)
        access = team_policy.Access(org_id="org", managed=managed, allowed_providers=("ollama",))
    elif policy == "unreadable":
        access = team_policy.Access(error="Could not read the organization policy")
    else:
        access = team_policy.Access(org_id="org", allowed_providers=("brindle-local",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)

    status, out = _send("POST", route, {"url": SERVER, "repo": str(repo)})
    assert (status, out.get("error", {}).get("code"), config.user_settings()["local_model_servers"], asked) == (
        403, "policy", before, [])
    if policy == "unreadable":
        assert access.error in str(out["error"])
        status, out = _send("GET", route)
        server, = out["servers"]
        assert (status, server["models"], server["blocked_by_org"]) == (200, [], True)
        assert _send("DELETE", route, {"base_url": before[0]})[0] == 200
        assert not config.user_settings().get("local_model_servers")


@pytest.mark.variant("a managed endpoint mismatch must hide offers from an otherwise allowed server kind")
def test_managed_gateway_blocks_server_offers(asked, monkeypatch):
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1"), False)
    access = team_policy.Access(org_id="org", managed=managed, allowed_providers=("ollama",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)

    server = local_models.check_server(SERVER)
    assert (server.blocked_by_org, server.models) == (True, ())

    endpoint = "https://gateway.example/v1"
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint=endpoint, model_ids=("b",)), False)
    access = team_policy.Access(org_id="org", managed=managed, allowed_models=("a", "b"))
    server = local_models.check_server(endpoint, confirmed=True)
    assert (server.blocked_by_org, server.models) == (False, ("b",))


@pytest.mark.parametrize("failure, reachable", [
    pytest.param("http", True, marks=pytest.mark.variant(
        "HTTP errors carry the complete request URL and take the reachable-server diagnostic path")),
    pytest.param("url", False, marks=pytest.mark.variant(
        "transport errors may embed a credential-bearing URL in their reason")),
    pytest.param("connection", False, marks=pytest.mark.variant(
        "a transport error without a URL retains its diagnostic reason")),
    pytest.param("query", False, marks=pytest.mark.variant(
        "a transport error may quote a query without the full endpoint")),
    pytest.param("userinfo", False, marks=pytest.mark.variant(
        "http.client can reject a legacy endpoint and quote its user info")),
])
def test_probe_hides_query_credentials(monkeypatch, failure, reachable):
    base_url = ("http://user:secret-value@localhost/v1" if failure == "userinfo"
                else SERVER + "/v1?api-key=secret-value")
    profile = profiles.Profile(name="legacy", description="", provider="native", prompt="",
                               base_url=base_url, model="a")

    reason = "Connection refused by test server"

    def fail(request, **kwargs):
        if failure == "http":
            raise urllib.error.HTTPError(request.full_url, 403, "denied", {}, io.BytesIO())
        if failure == "userinfo":
            raise http.client.InvalidURL("Invalid port: 'secret-value@localhost'")
        details = {"url": request.full_url, "connection": ConnectionRefusedError(reason),
                   "query": "Invalid query: api-key=secret-value"}
        raise urllib.error.URLError(details[failure])

    monkeypatch.setattr("urllib.request.urlopen", fail)
    ok, detail = runner.probe(runner.endpoint_for(profile))
    assert ok is reachable
    assert "secret-value" not in detail
    if failure == "connection":
        assert reason in detail


def test_doctor_native_checks_hide_legacy_endpoint_credentials(monkeypatch):
    base_url = SERVER + "/v1?api-key=secret-value"
    statuses = {"offline": (False, "Connection refused"), "unknown-context": (True, "is available"),
                "small-context": (True, "is available")}
    legacy = [profiles.Profile(name=model, description="", provider="native", prompt="",
                               base_url=base_url, model=model, context_tokens=8192) for model in statuses]
    monkeypatch.setattr(profiles, "list_profiles", lambda root: legacy)
    monkeypatch.setattr(runner, "probe", lambda endpoint: statuses[endpoint.model])
    monkeypatch.setattr(runner, "is_ollama", lambda endpoint: True)
    monkeypatch.setattr(runner, "server_context", lambda endpoint: 4096 if endpoint.model == "small-context" else None)

    checks = doctor.native_checks(None)
    assert {check.name for check in checks} == {
        "model offline", "model unknown-context", "model small-context", "context unknown-context", "context small-context",
    }
    assert all("secret-value" not in check.detail for check in checks)


def test_another_server_is_kept_until_it_and_its_models_are_removed(asked, repo, monkeypatch):
    kept = local_models.save_server("127.0.0.1:9000")
    assert kept.models == ("a", "b")
    assert local_models.save_server("http://127.0.0.1:1234").problem    # LM Studio's port: nothing answers
    local_models.save_server("https://models.example.com", confirmed=True)
    assert [s.base_url for s in local_models.saved_servers()] == [kept.base_url, "https://models.example.com/v1"]

    def guard(*args):
        raise airgap.AirGapError("air-gapped")

    monkeypatch.setattr(airgap, "guard", guard)
    del asked[:]
    assert [s.code for s in local_models.saved_servers()] == ["", "airgap"]
    assert len(asked) == 1
    name = local_models.save_model(kept.base_url, "a", []).profile
    assert refused(local_models.forget_server, kept.base_url) == "has_models"
    seen, = local_models.saved_models()
    local_models.save_model(kept.base_url, "a", [], context_tokens=4096)     # another window
    with pytest.raises(ServiceError) as stale:
        local_models.forget_model(name, str(repo), expected=seen)
    assert stale.value.code == "changed"
    seen, = local_models.saved_models()
    local_models.forget_model(name, str(repo), expected=seen)
    local_models.forget_server(kept.base_url)
    local_models.forget_server("https://models.example.com/v1")
    assert local_models.saved_servers() == []


# -- saving it ---------------------------------------------------------------------


def _order(repo, size):
    return cascade.workers(config.load_repo_config(repo), str(repo), size, availability=lambda name: None).order


def test_save_routes_the_chosen_sizes_and_undo_restores(repo):
    before = {"heavy": {"always": "dev.claude-opus"}}
    config.set_user("routing_rules", before)
    usual = _order(repo, "light")
    saved = local_models.save_model(SERVER, "qwen/coder:7b", ["light", "medium"], repo_root=str(repo))
    profile = profiles.load_profile(saved.profile, str(repo))
    assert (profile.provider, profile.model, profile.base_url) == ("native", "qwen/coder:7b", f"{SERVER}/v1")
    assert not profile.api_key_env and _order(repo, "light")[0] == _order(repo, "medium")[0] == saved.profile
    # Another model takes a size over; saving again with fewer sizes lets go of the rest.
    other = local_models.save_model(SERVER, "other", ["medium"])
    again = local_models.save_model(SERVER, "qwen/coder:7b", ["light"])
    assert {m.profile: m.sizes for m in local_models.saved_models()} == {
        saved.profile: ("light",), other.profile: ("medium",)} and again.sizes == ("light",)
    # A context size is written to the model's agent, and a save that names none keeps it.
    for context in (20_000, 9_000, None):
        local_models.save_model(SERVER, "qwen/coder:7b", ["light"], context_tokens=context)
    assert profiles.load_profile(saved.profile, str(repo)).context_tokens == 9_000
    assert refused(local_models.save_model, SERVER, "qwen/coder:7b", ["heavy"], context_tokens=1) == "already_routed"
    assert {m.profile: m.context_tokens for m in local_models.saved_models()} == {
        saved.profile: 9_000, other.profile: None}
    for name in (saved.profile, other.profile):
        local_models.forget_model(name, str(repo))
    assert config.user_settings()["routing_rules"] == before and not local_models.saved_models()
    assert _order(repo, "light") == usual


@pytest.mark.parametrize("key, value", [
    pytest.param("routing_rules", {"light": {"always": "developer"}}, marks=pytest.mark.variant(
        "a per-size rule the person wrote must count as routed")),
    pytest.param("routing_light", runtime.PICK_ID, marks=pytest.mark.variant(
        "the managed runtime's pick would still read as on while its tasks went elsewhere")),
    pytest.param("routing", {"Light": ["developer"]}, marks=pytest.mark.variant(
        "the tier-list key, with a capitalised size, must count as routed too")),
])
def test_save_refuses_a_size_the_person_already_routed(repo, key, value):
    config.set_user(key, value)
    before, usual = config.user_settings(), _order(repo, "light")
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "already_routed"
    assert not local_models.saved_models()      # the profile made for it is gone again
    assert config.user_settings() == before and _order(repo, "light") == usual
    assert local_models.save_model(SERVER, "a", ["medium"]).sizes == ("medium",)


def test_undo_leaves_the_persons_own_choices_alone(repo, monkeypatch):
    name = local_models.save_model(SERVER, "a", ["medium"]).profile
    config.set_user("agent_models", {"qa": {"heavy": [name]}})
    assert refused(local_models.forget_model, name, str(repo)) == "still_routed"
    config.set_user("agent_models", {})
    rules = {"medium": {"always": name}}
    path = config.user_profiles_dir() / f"{name}.md"

    def unlogged(*args):
        raise OSError("governance log unavailable")

    with monkeypatch.context() as broken:       # refused last of all: the routing comes back
        broken.setattr("brindle.agents._record_change", unlogged)
        assert refused(local_models.forget_model, name, str(repo)) == "conflict"
    assert config.user_settings()["routing_rules"] == rules and path.exists()
    child = path.with_name("mine.md")
    child.write_text(f"---\nname: mine\nextends: {name}\n---\n", encoding="utf-8")
    assert refused(local_models.forget_model, name, str(repo)) == "extended"
    child.unlink()
    edited = path.read_text(encoding="utf-8") + "My own instructions\n"
    path.write_text(edited, encoding="utf-8")
    assert refused(local_models.forget_model, name, str(repo)) == "not_saved_here"
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "profile_exists"
    assert path.read_text(encoding="utf-8") == edited and config.user_settings()["routing_rules"] == rules


@pytest.mark.variant("a race: the settings file is replaced while undo works out its change to it")
def test_undo_keeps_a_rule_saved_meanwhile(repo, monkeypatch):
    name = local_models.save_model(SERVER, "a", ["light", "medium"]).profile
    edited = {"light": {"always": name}, "medium": {"always": "developer"}}
    update_user, edits = config.update_user, [edited]

    def raced(key, change):
        def then_edited(now):
            value = change(now)
            if edits:       # a writer that went ahead without the lock: brindle works its change out again
                config.user_config_path().write_text(json.dumps({"routing_rules": edits.pop()}), encoding="utf-8")
            return value

        return update_user(key, then_edited)

    monkeypatch.setattr(config, "update_user", raced)
    local_models.forget_model(name, str(repo))
    assert not edits and config.user_settings()["routing_rules"] == {"medium": {"always": "developer"}}


def test_a_save_is_refused_once_another_window_saved_first(repo, machine, monkeypatch):
    """The other window commits after this one's read and just before its locked write."""
    from test_daemon_actions import _send

    mine, other = (local_models.save_model(SERVER, model, sizes).profile for model, sizes in (("a", []), ("b", [])))
    shown = _send("GET", "/v1/local-models/saved")[1]["models"]
    theirs = {"light": {"always": other}}
    update_user, together = config.update_user, config.update_user_together

    def after_theirs(key, change):
        update_user(key, lambda now: theirs)
        return update_user(key, change)

    save = {"url": SERVER, "model": "a", "sizes": ["light"], "expected": shown}
    with monkeypatch.context() as raced:
        raced.setattr(config, "update_user", after_theirs)
        code, out = _send("POST", "/v1/local-models/saved", save)
    assert (code, out.get("error", {}).get("code")) == (409, "changed"), out
    assert config.user_settings()["routing_rules"] == theirs
    shown = _send("GET", "/v1/local-models/saved")[1]["models"]     # looked at again, it can take the size over
    assert _send("POST", "/v1/local-models/saved", {**save, "expected": shown})[1]["sizes"] == ["light"]
    assert {m.profile: m.sizes for m in local_models.saved_models()} == {mine: ("light",), other: ()}
    # The context size is in the model's file, not the settings, and is compared too.
    local_models.save_model(SERVER, "a", ["light"], context_tokens=9000)
    stale = [{**m, "context_tokens": None} for m in _send("GET", "/v1/local-models/saved")[1]["models"]]
    assert _send("POST", "/v1/local-models/saved", {**save, "context_tokens": 5000, "expected": stale})[0] == 409
    assert {m.context_tokens for m in local_models.saved_models()} == {9000, None}

    def after_their_settings(change):
        together(lambda user: user.update(local_runtime_parallel=3))
        return together(change)

    monkeypatch.setattr(config, "update_user_together", after_their_settings)
    body = {"changes": {"parallel": 2}, "expected": {"parallel": None}}
    code, out = _send("PUT", "/v1/local-models/runtime/settings", body)
    assert (code, out.get("error", {}).get("code")) == (409, "changed"), out
    assert config.user_settings()["local_runtime_parallel"] == 3


def test_a_model_is_removed_with_no_project_open(repo, db, monkeypatch):
    from test_daemon_actions import _send

    from brindle import agents
    from brindle.pro import audit_chain, audit_export

    ent = SimpleNamespace(plan="enterprise", sub="person", org_id="org", features=set())
    monkeypatch.setattr(agents, "_entitlement", lambda: ent)
    db.add_workspace(Workspace("ws000001", str(repo), "proj", "root", "main", None, str(repo), None,
                               "brindle-test-proj", time.time()))
    name = local_models.save_model(SERVER, "a", ["light"]).profile
    rules = config.user_settings()["routing_rules"]

    def remove():
        code, out = _send("DELETE", f"/v1/local-models/saved/{name}")
        return code, out.get("error", {}).get("code")

    child = repo / ".brindle" / "agents" / "mine.md"
    child.parent.mkdir(parents=True)
    child.write_text(f"---\nname: mine\nextends: {name}\n---\n", encoding="utf-8")
    assert remove() == (409, "extended")        # by an agent of a project that isn't open
    child.unlink()
    settings = config.scope_paths(repo)["repo"]
    for key, value in (("routing_rules", {"heavy": {"always": name}}), ("second_review", {"heavy": name})):
        config.set_repo(repo, key, value)
        assert remove() == (409, "still_routed")    # by that project's own choice, which no agent extends
        settings.unlink()
    settings.write_text("{", encoding="utf-8")
    assert remove() == (409, "settings")        # unreadable: it may name the model
    settings.unlink()
    # No reference to it: another agent whose name begins with this one's, or the name where no profile is chosen.
    config.set_repo(repo, "services", [{"name": "db", "image": "db", "env": {"LABEL": name}}])
    config.set_repo(repo, "routing_rules", {"heavy": {"always": f"{name}-backup"}})
    config.set_user("agent_models", {"qa": {"heavy": [f"{name}-backup"]}})
    assert remove() == (409, "conflict")        # the plan's governance log can't be kept
    assert config.user_settings()["routing_rules"] == rules and local_models.saved_models()
    ent.features = {"audit"}
    assert remove() == (200, None)
    assert not local_models.saved_models() and "routing_rules" not in config.user_settings()
    log, = audit_export.log_files(audit_chain.audit_dir())
    assert [record["event"]["action"] for record in audit_chain.read_records(log)] == ["removed"]


@pytest.mark.variant("a later change to the profile's template must not make saved ones count as edited")
def test_a_model_saved_by_an_older_brindle_can_still_be_undone(repo, monkeypatch):
    with monkeypatch.context() as older:
        older.setattr(local_models, "_DESCRIPTION", "What an older version wrote")
        name = local_models.save_model(SERVER, "a", ["light"]).profile
    assert [m.profile for m in local_models.saved_models()] == [name]
    local_models.forget_model(name, str(repo))
    assert not local_models.saved_models()


@pytest.mark.parametrize("model, policy, code", [
    ("a\nprovider: claude", team_policy.Access(), "invalid_model"),
    ("a", team_policy.Access(org_id="org", allowed_providers=["claude"]), "policy"),
])
def test_save_refuses_an_unsafe_name_and_the_orgs_policy(repo, monkeypatch, model, policy, code):
    monkeypatch.setattr(team_policy, "access", lambda root: policy)
    assert refused(local_models.save_model, SERVER, model, ["light"], repo_root=str(repo)) == code
    assert not local_models.saved_models() and "routing_rules" not in config.user_settings()


# -- brindle's own runtime ---------------------------------------------------------


def test_setup_runs_once_in_the_background_and_reports_bytes(repo, machine, monkeypatch):
    config.set_repo(repo, "local_runtime_model_path", str(repo / "theirs.gguf"))
    config.set_repo(repo, "local_runtime_extra", {"host": 1})
    offer = local_models.runtime_status(str(repo)).offer
    assert offer.model == runtime.PREFERRED_MODEL and not offer.custom and offer.size
    monkeypatch.setattr("brindle.native.runner.llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)

    def engine(say, progress):
        progress(runtime.Progress("download", "engine", 5, 10))
        raise OSError("disk full")

    monkeypatch.setattr(runtime, "ensure_engine", engine)
    queued, seen = [], []

    def start(offer_id=offer.id):
        return local_models.start_setup(str(repo), offer_id, on_change=seen.append, background=queued.append)

    assert refused(start, "another selection") == "changed"
    job = start()
    assert start() is job and len(queued) == 1
    assert refused(local_models.plan_removal) == "busy"
    queued.pop()()
    assert [(j.phase, j.file, j.received, j.total) for j in seen[:2]] == [
        ("prepare", None, 0, None), ("download", "engine", 5, 10)]
    ended = local_models.setup_job()
    assert (ended.id, ended.state, ended.code) == (job.id, "failed", "engine") and ended == seen[-1]

    # Try again: a new job. The person edits their settings before it gets to run.
    assert start().id != job.id
    config.set_user("local_runtime_extra", {"threads": 3})
    queued.pop()()
    assert local_models.setup_job().code == "changed"
    monkeypatch.setattr(local_setup, "setup_runtime", lambda root, **kw: local_setup._ready("m"))
    start(local_models.runtime_status(str(repo)).offer.id)
    queued.pop()()
    assert local_models.setup_job().state == "done" and "routing_light" not in config.user_settings()


def test_a_policy_change_stops_a_queued_setup_or_download(repo, machine, monkeypatch):
    offer = local_models.runtime_status(str(repo)).offer
    ran, queued = [], []

    def refuse():
        monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(error="can't read the policy"))

    def work(*args, progress, **kwargs):
        ran.append("side effects")
        refuse()                                        # while it downloads
        progress(runtime.Progress("launch"))
        ran.append("launched")
        return local_setup._ready("m")

    monkeypatch.setattr(local_setup, "setup_runtime", work)
    monkeypatch.setattr(local_setup, "download_model", work)

    def run(start, *args):
        monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access())
        start(str(repo), *args, background=queued.append)
        return queued.pop()

    for start, arg in ((local_models.start_setup, offer.id), (local_models.start_download, offer.model)):
        job = run(start, arg)
        refuse()                                        # while it is queued
        job()
        assert (local_models.setup_job().code, ran) == ("policy", [])


@pytest.mark.parametrize("entry", [
    pytest.param("status", marks=pytest.mark.variant("a required gateway suppresses an otherwise allowed runtime offer")),
    pytest.param("setup", marks=pytest.mark.variant("a required gateway blocks setup before it queues installation")),
    pytest.param("download", marks=pytest.mark.variant("a required gateway blocks fetching otherwise allowed weights")),
    pytest.param("launch", marks=pytest.mark.variant("a required gateway blocks process admission for an allowed runtime")),
    pytest.param("listed", marks=pytest.mark.variant("an assigned runtime remains visible with its gateway refusal")),
])
def test_required_gateway_refuses_local_runtime(repo, machine, monkeypatch, entry):
    root = str(repo)
    offer = local_models.runtime_status(root).offer
    managed = managed_models.Managed("org", team_policy.ProviderConfig(
        "openai-compatible", endpoint="https://gateway.example/v1"), False)
    access = team_policy.Access(org_id="org", managed=managed,
                                allowed_providers=("brindle-local",), allowed_models=(offer.model,))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    queued = []

    if entry == "status":
        status = local_models.runtime_status(root)
        assert status.offer is None and status.refusal[0] == "policy"
    elif entry == "setup":
        assert refused(local_models.start_setup, root, offer.id, background=queued.append) == "policy"
    elif entry == "download":
        assert refused(local_models.start_download, root, offer.model, background=queued.append) == "policy"
    elif entry == "launch":
        choice = runtime.selection(offer.model, config.user_settings())
        with pytest.raises(serve.LaunchDenied) as caught:
            serve._launch_policy(root, offer.model, [], choice)
        assert caught.value.code == "policy"
    else:
        pick = local_models._pick(offer.model)
        tier = next(iter(pick.tiers))
        config.set_user(f"routing_{tier}", pick.id)
        row, = local_models.runtime_models(repo_root=root)
        assert row.assigned == (tier,) and row.refused
    assert not queued


@pytest.mark.variant("Regression: a download that waited for its lock fetched a model no longer allowed")
def test_a_download_asks_again_once_it_may_fetch(repo, machine, monkeypatch):
    """The wait for the download lock can be long: permission is taken away during it."""
    offer = local_models.runtime_status(str(repo)).offer
    fetched, queued = [], []

    def revoked_while_waiting():
        monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(allowed_profiles=()))

    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access())
    monkeypatch.setattr(runtime, "_require_platform", revoked_while_waiting)     # just before the lock
    monkeypatch.setattr(runtime, "_require_free", lambda *args: None)
    monkeypatch.setattr(runtime, "_download", lambda *args: fetched.append(True))
    local_models.start_download(str(repo), offer.model, background=queued.append)
    queued.pop()()
    assert (local_models.setup_job().code, fetched) == ("policy", [])


@pytest.mark.parametrize("during", [
    pytest.param("engine", marks=pytest.mark.variant("a policy revoked while the engine installs must stop the download")),
    pytest.param("engine_disabled", marks=pytest.mark.variant("turned off while the engine installs: not reported as a change")),
    pytest.param("download", marks=pytest.mark.variant("the recheck must judge the confirmed model, not the default")),
    pytest.param("launch", marks=pytest.mark.variant("the recheck must come after the launch's locks and checks")),
    pytest.param("admission", marks=pytest.mark.variant("a policy revoked while process admission waits must stop the spawn")),
    pytest.param("selection", marks=pytest.mark.variant("a flag edit while admission waits must invalidate the confirmed launch")),
    pytest.param("disabled", marks=pytest.mark.variant("a runtime disabled during admission must retain its refusal code")),
])
def test_a_policy_change_during_setup_stops_the_launch(repo, machine, monkeypatch, during):
    """``download``: the default moves to an allowed model of the person's own while the confirmed one is
    refused. ``launch``: the refusal lands once the launch holds its locks and has passed its checks.
    ``admission``: while the start waits for room, the last wait there is."""
    offer = local_models.runtime_status(str(repo)).offer
    weights = repo / "mine.gguf"
    weights.write_bytes(b"weights")
    denied, queued = [], []
    policy = team_policy.Access()
    monkeypatch.setattr(team_policy, "access", lambda root: policy)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)

    fetched = []

    def download(*args, **kwargs):
        nonlocal policy
        kwargs["check"]()           # as ensure_model does, before it fetches anything
        fetched.append(True)
        if during == "download":
            config.set_user("local_runtime_model_path", str(weights))
            policy = team_policy.Access(allowed_profiles=())

    def engine_path():
        nonlocal policy
        if during == "launch":
            policy = team_policy.Access(allowed_profiles=())
        return repo / "llama-server"

    def install_engine(*args, **kwargs):
        nonlocal policy
        if during == "engine":
            policy = team_policy.Access(allowed_profiles=())
        elif during == "engine_disabled":
            config.set_user("local_runtime", False)

    monkeypatch.setattr(runtime, "ensure_engine", install_engine)
    monkeypatch.setattr(runtime, "ensure_model", download)
    monkeypatch.setattr(runtime, "engine_path", engine_path)
    monkeypatch.setattr(runtime, "model_path", lambda name: repo / "model.gguf")
    admit, popen = serve.spawn._admit, serve.spawn.subprocess.Popen

    def admitted(end, deadline, skip, what, *args, **kwargs):
        nonlocal policy
        if "llama-server" in what:
            if during == "admission":
                policy = team_policy.Access(allowed_profiles=())
            elif during == "selection":
                config.set_user("local_runtime_extra", {"threads": 3})
            elif during == "disabled":
                config.set_user("local_runtime", False)
        admit(end, deadline, skip, what, *args, **kwargs)

    def child(argv, *args, **kwargs):
        if "llama-server" in str(argv[0]):
            pytest.fail("launched a refused model")
        return popen(argv, *args, **kwargs)

    monkeypatch.setattr(serve.spawn, "_admit", admitted)
    monkeypatch.setattr(serve.spawn.subprocess, "Popen", child)

    local_models.start_setup(str(repo), offer.id, background=queued.append)
    queued.pop()()
    expected_code = {"selection": "changed", "disabled": "disabled", "engine_disabled": "disabled"}.get(during, "policy")
    assert local_models.setup_job().code == expected_code
    assert bool(fetched) == (not during.startswith("engine"))


def _small(monkeypatch):
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 4)


def _policy(monkeypatch):
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(error="can't read the policy"))


@pytest.mark.parametrize("change, code", [
    pytest.param(_small, "no_model", marks=pytest.mark.variant(
        "nothing fits, so there is no automatic choice either; cleanup must still work")),
    pytest.param(_policy, "policy", marks=pytest.mark.variant(
        "an unreadable policy refuses setup, download and routing in the app, not only the CLI")),
    (lambda monkeypatch: config.set_user("local_runtime", False), "disabled"),
    pytest.param(lambda monkeypatch: config.set_user("local_runtime_extra", {"host": 1}), "settings",
                 marks=pytest.mark.variant("a flag edited in by hand must stop setup and routing, not only a save")),
])
def test_refusals_come_before_setup_and_routing_and_leave_cleanup(repo, machine, monkeypatch, change, code):
    offer = local_models.runtime_status(str(repo)).offer
    config.set_user("routing_light", runtime.PICK_ID)
    config.set_repo(repo, "routing", {"light": ["developer"]})
    change(monkeypatch)
    status = local_models.runtime_status(str(repo))
    assert status.offer is None and status.refusal[0] == code
    assert status.routing["light"] == local_models.SizeRouting(True, False, True) and status.size == 0
    assert refused(local_models.start_setup, str(repo), offer.id, background=pytest.fail) == code
    if code != "settings":      # a server's flags don't matter to a download
        assert refused(local_models.start_download, str(repo), runtime.PREFERRED_MODEL, background=pytest.fail) == code
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == code
    local_models.turn_off_routing()
    assert not local_models.runtime_status(str(repo)).routing["light"].routed


def test_unreadable_settings_are_unknown_not_off(repo, machine):
    name = local_models.save_model(SERVER, "saved", []).profile
    config.set_repo(repo, "routing", {"light": ["developer"]})
    for path in (config.user_config_path(), config.scope_paths(repo)["local"]):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{", encoding="utf-8")
    status = local_models.runtime_status(str(repo))
    # The shared file alone settles that the repo routes Light itself.
    assert status.routing["light"] == local_models.SizeRouting(None, None, True)
    assert status.refusal[0] == "settings" and status.overrides is None
    assert {m.assigned for m in local_models.runtime_models()} == {None}
    assert refused(local_models.save_runtime_settings, {"parallel": 2}) == "settings"
    assert refused(local_models.save_model, SERVER, "a", ["light"]) == "settings"
    assert refused(local_models.turn_off_routing) == "settings"
    assert refused(local_models.forget_model, name, str(repo)) == "settings"
    assert [path.stem for path in config.user_profiles_dir().glob("*.md")] == [name]


def test_routing_is_saved_only_for_what_was_confirmed(repo, machine, monkeypatch):
    offer = local_models.runtime_status(str(repo)).offer
    monkeypatch.setattr(worker_models, "_ready", lambda m, signed_in: False)
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "not_ready"

    def edited_meanwhile(m, signed_in):
        config.set_user("local_runtime_extra", {"threads": 3})
        return True

    monkeypatch.setattr(worker_models, "_ready", edited_meanwhile)
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "changed"
    assert "routing_light" not in config.user_settings()
    offer = local_models.runtime_status(str(repo)).offer
    monkeypatch.setattr(worker_models, "_ready", lambda m, signed_in: True)
    local_models.turn_on_routing(str(repo), offer.id)
    assert config.load_repo_config(repo).routing["light"] == [runtime.DEVELOPER_PROFILE]
    # The person's own Light choice is neither replaced nor cleared.
    config.set_user("routing_light", "claude-haiku")
    assert refused(local_models.turn_on_routing, str(repo), offer.id) == "already_routed"
    local_models.turn_off_routing()
    assert config.user_settings()["routing_light"] == "claude-haiku"


@pytest.mark.variant("the brindle-local grant allows a built-in download through the job")
def test_download_with_brindle_local_grant(repo, machine, monkeypatch):
    model, queued, fetched = runtime.SMALL_MODEL, [], []
    access = team_policy.Access(org_id="org", allowed_providers=("brindle-local",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(runtime, "ensure_model", lambda name, *args, **kwargs: fetched.append(name))

    local_models.start_download(str(repo), model, background=queued.append)
    queued.pop()()
    assert local_models.setup_job().state == "done" and fetched == [model]


def test_a_chosen_model_is_downloaded_set_up_and_routed(repo, machine, monkeypatch):
    root, small, queued, started = str(repo), runtime.SMALL_MODEL, [], []
    fetched = []
    monkeypatch.setattr(runtime, "ensure_model", lambda model, say, progress, **kw: fetched.append(model))

    def download(model=small):
        return local_models.start_download(root, model, background=queued.append)

    job = download()
    assert download() is job and (job.kind, job.model) == ("download", small)
    offer = local_models.runtime_status(root, small).offer
    assert offer.model == small != local_models.runtime_status(root).offer.model
    assert refused(download, "qwen4-35b") == "busy"
    assert refused(local_models.start_setup, root, offer.id, model=small, background=queued.append) == "busy"
    queued.pop()()
    assert local_models.setup_job().state == "done" and fetched == [small]

    monkeypatch.setattr("brindle.native.runner.llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "ensure_engine", lambda say, progress: None)
    monkeypatch.setattr(serve, "start_llama", lambda server, **kw: started.extend(server.models))
    monkeypatch.setattr(serve, "wait_reachable", lambda *args, **kw: True)
    local_models.start_setup(root, offer.id, model=small, background=queued.append)
    queued.pop()()
    assert local_models.setup_job().state == "done" and started == [small]

    monkeypatch.setattr(worker_models, "_ready", lambda m, signed_in: True)
    config.set_user("routing_light", runtime.PICK_ID)
    assert refused(local_models.turn_on_routing, root, offer.id, model=small, size="medium") == "size_not_offered"
    # Light went to the preferred model since the person looked: neither taken over nor turned off.
    assert refused(local_models.turn_on_routing, root, offer.id, model=small, expected=None) == "changed"
    local_models.turn_off_routing(model=small)
    assert config.user_settings()["routing_light"] == runtime.PICK_ID
    local_models.turn_on_routing(root, offer.id, model=small, expected=runtime.PREFERRED_MODEL)
    assert {m.name for m in local_models.runtime_models() if m.assigned} == {small}
    large = runtime.LARGE_MODEL
    large_offer = local_models.runtime_status(root, large).offer
    local_models.turn_on_routing(root, large_offer.id, model=large, size="medium")
    routing = config.load_repo_config(repo).routing
    assert (routing["light"], routing["medium"]) == ([f"dev.{small}"], [f"dev.{large}"])
    assert {f"dev.{small}", f"dev.{large}"} <= runtime.active_profiles(root)
    local_models.turn_off_routing("medium")
    assert {m.name for m in local_models.runtime_models() if m.assigned} == {small}
    assert f"dev.{large}" not in config.load_repo_config(repo).routing["medium"]
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 16)
    assert {m.name for m in local_models.runtime_models() if m.fits} == {small}
    assert refused(download, runtime.PREFERRED_MODEL) == "no_model"
    assert refused(download, "../elsewhere") == refused(local_models.plan_removal, "../elsewhere") == "unknown_model"


def test_runtime_settings_are_the_persons_own_and_saved_together(repo, machine):
    weights = repo / "mine.gguf"
    weights.write_bytes(b"weights")
    good = {"model_path": str(weights), "context_tokens": 8192, "parallel": 2, "extra": {"threads": 3}}
    saved = local_models.save_runtime_settings(good)
    assert {field: getattr(saved, field) for field in good} == good and saved.problem is None
    assert sys.platform == "win32" or not runtime._root().stat().st_mode & 0o077    # made before any install
    custom = local_models.runtime_status(str(repo)).offer
    assert custom.custom and custom.model == runtime.CUSTOM_MODEL
    assert {m.name for m in local_models.runtime_models()} == {*runtime.MODELS, custom.model}
    assert not local_models.runtime_status(str(repo), runtime.SMALL_MODEL).offer.custom
    assert refused(local_models.start_download, str(repo), custom.model) == "unknown_model"
    config.set_repo(repo, "local_runtime", True)
    custom_review = f"review.{custom.model}"
    assert custom_review in runtime.active_profiles(str(repo))
    config.set_user("routing_light", runtime.PICK_ID)
    config.set_repo(repo, "review_profile", custom_review)
    assert custom_review in runtime.active_profiles(str(repo))
    review = runner.endpoint_for(profiles.load_profile(custom_review, str(repo)))
    assert (review.model, review.base_url) == (custom.model, serve.llama_base_url(custom.model))
    before = config.user_settings()
    for bad in ({"extra": {"host": 1}}, {"lora_path": str(repo / "missing.gguf")}, {"parallel": True}):
        assert refused(local_models.save_runtime_settings, {"context_tokens": 4096, **bad}) == "invalid_settings"
    assert refused(local_models.save_runtime_settings, {"api-key-file": "x"}) == "invalid"
    assert config.user_settings() == before
    # A repo sets sizes for servers started from it, and status says so; its files and flags count for nothing.
    config.set_repo(repo, "local_runtime_context_tokens", 1000)
    config.set_repo(repo, "local_runtime_extra", {"threads": 9})
    config.set_local(repo, "local_runtime_context_tokens", 2000)
    assert local_models.runtime_status(str(repo)).overrides == {"context_tokens": 2000}
    assert local_models.runtime_settings() == saved
    weights.unlink()
    assert local_models.runtime_settings().problem
    assert local_models.save_runtime_settings({"model_path": None}).problem is None


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_a_running_model_is_reported_and_stopped_only_once_unused(repo, db, machine, monkeypatch):
    """What a restarted daemon still knows: the servers are on record, and no job is."""
    used, loading = runtime.PREFERRED_MODEL, runtime.SMALL_MODEL
    pids = {used: 4101, loading: 4102}
    for name, pid in pids.items():
        monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
        serve.record_started(serve.llama_base_url(name).removesuffix("/v1"), pid)
    monkeypatch.setattr(runner, "llama_status", lambda endpoint, seconds: (
        True, None if endpoint.base_url == serve.llama_base_url(loading) else True))
    monkeypatch.setattr("brindle.check_share.process_memory", lambda: {pids[used]: (1, 1, 5000)})
    monkeypatch.setattr("brindle.tmux.list_panes", lambda: {})
    db.add_workspace(Workspace("ws000001", str(repo), "proj", "root", "main", None, str(repo), None,
                               "brindle-test-proj", time.time()))
    # A profile of the person's own on the built-in one holds that model too.
    config.user_profiles_dir().mkdir(parents=True, exist_ok=True)
    (config.user_profiles_dir() / "mine.md").write_text(f"---\nname: mine\nextends: dev.{used}\n---\n",
                                                        encoding="utf-8")
    db.add_agent(Agent("local001", "ws000001", "mine", "native", None, "assign", "working", "", None,
                       time.time()))
    assert runner.run_native(db, "local001", exit_when_idle=True) == 0
    db.set_status("local001", "working")
    # Edited under the running worker: it goes on using the server it started with.
    (config.user_profiles_dir() / "mine.md").write_text(
        "---\nname: mine\nprovider: native\nbase_url: https://models.example/v1\nmodel: other\n---\n",
        encoding="utf-8")

    facts = {m.name: (m.running, m.starting, m.memory, m.agents) for m in local_models.runtime_models(db)}
    assert facts == {used: (True, False, 5000, 1), loading: (True, True, None, 0),
                     runtime.LARGE_MODEL: (False, False, 0, 0)}

    stopped = []
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    monkeypatch.setattr("brindle.procs.alive", lambda pid: pid not in stopped)
    with pytest.raises(ServiceError) as caught:
        local_models.stop_model(db, used)
    assert (caught.value.code, stopped) == ("in_use", [])
    swept = []
    with monkeypatch.context() as sweep:     # the automatic sweep spares it too
        sweep.setattr(serve, "_stop_group", lambda pid, birth, grace: swept.append(pid) and False)
        serve.stop_unused(db)
        assert swept == [pids[loading]]
        # A running agent whose profile can't be read: which server it uses is unknown.
        db.add_agent(Agent("gone0001", "ws000001", "no-such", "native", None, "assign", "working", "", None,
                           time.time()))
        assert refused(local_models.stop_model, db, used) == "unreadable" and serve.stop_unused(db) == []
        assert swept == [pids[loading]]
        db.set_status("gone0001", "done")
        # So is a runner that started and left no record of its server.
        db.set_mark("local001", serve.ENDPOINT_MARK, None)
        assert refused(local_models.stop_model, db, used) == "unreadable" and serve.stop_unused(db) == []
    db.set_status("local001", "done")
    assert local_models.stop_model(db, used) and stopped == [pids[used]]
    assert not local_models.stop_model(db, used)
    assert set(serve.started_servers().values()) == {pids[loading]}     # the other one is left alone


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_a_chat_routed_to_a_model_holds_it_and_unknown_use_stops_nothing(repo, db, machine, monkeypatch):
    model = runtime.PREFERRED_MODEL
    host = serve.llama_base_url(model).removesuffix("/v1")
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(host, 4101)
    stopped = []
    monkeypatch.setattr(runner, "llama_status", lambda endpoint, seconds: (True, True))
    monkeypatch.setattr("brindle.check_share.process_memory", lambda: {})
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    monkeypatch.setattr("brindle.tmux.list_panes", lambda: {})
    monkeypatch.setattr(serve, "local_servers", lambda root: [serve.Server(host)])
    db.add_workspace(Workspace("ws000001", str(repo), "proj", "root", "main", None, str(repo), None,
                               "brindle-test-proj", time.time()))
    db.add_agent(Agent("chat0001", "ws000001", "supervisor", "claude", None, "interactive", "working", "", None,
                       time.time()))
    agents_on = lambda: next(m.agents for m in local_models.runtime_models(db) if m.name == model)
    assert agents_on() == 1 and refused(local_models.stop_model, db, model) == "in_use"

    def unreadable(*args):
        raise OSError("denied")

    def no_panes():
        raise tmux.PanesUnknown("no answer", {})

    for target, name, fails in ((serve, "local_servers", unreadable), (tmux, "list_panes", no_panes)):
        with monkeypatch.context() as broken:
            broken.setattr(target, name, fails)
            assert agents_on() is None and refused(local_models.stop_model, db, model) == "unreadable"
    settings = repo / ".brindle" / "config.json"
    settings.parent.mkdir(exist_ok=True)
    good = settings.read_text() if settings.exists() else "{}"
    settings.write_text("{")                # listing profiles shrugs this off; use must not
    assert agents_on() is None and serve.stop_unused(db) == []
    settings.write_text(good)
    monkeypatch.setattr(serve, "local_servers", unreadable)
    assert serve.stop_unused(db) == []
    assert stopped == [] and serve.started_servers()


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_a_cancel_holds_through_the_final_check_and_is_refused_once_installing(repo, tiny, monkeypatch):
    payload, part = tiny
    dest = part.with_name(runtime.MODELS["test-model"].files[0].name)
    queued, refusals = [], []
    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *a, **kw: _Body(payload))
    matches, replace = runtime._matches, runtime.private_file.replace

    def cancel_while_verifying(path, *args, **kw):
        if path == part and part.exists():
            local_models.cancel_job(job.id)
        return matches(path, *args, **kw)

    monkeypatch.setattr(runtime, "_matches", cancel_while_verifying)
    job = local_models.start_download(str(repo), "test-model", background=queued.append)
    queued.pop()()
    assert local_models.setup_job().code == "cancelled" and part.exists() and not dest.exists()
    # The same when the check then fails: nothing is discarded.
    part.write_bytes(b"")
    with monkeypatch.context() as corrupt:
        corrupt.setattr(runtime.urllib.request, "urlopen", lambda *a, **kw: _Body(b"x" * len(payload)))
        job = local_models.start_download(str(repo), "test-model", background=queued.append)
        queued.pop()()
    assert local_models.setup_job().code == "cancelled" and part.exists() and not dest.exists()

    def cancel_while_installing(source, target):
        if source == part:
            refusals.append(refused(local_models.cancel_job, job.id))
        replace(source, target)

    monkeypatch.setattr(runtime, "_matches", matches)
    monkeypatch.setattr(runtime.private_file, "replace", cancel_while_installing)
    job = local_models.start_download(str(repo), "test-model", background=queued.append)
    queued.pop()()
    assert refusals == ["not_cancellable"] and local_models.setup_job().state == "done" and dest.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
@pytest.mark.parametrize("held", [
    None,
    pytest.param(b"x", marks=pytest.mark.variant("a right-sized file that fails its checksum is fetched whole")),
])
def test_no_fetch_starts_without_room_for_it(tiny, monkeypatch, held):
    """None: the engine, whose size only the server tells."""
    payload, part = tiny
    folder = part.parent
    folder.mkdir(parents=True)
    monkeypatch.setattr("brindle.disk.free_bytes", lambda path: len(payload) - 1)
    headers = {}

    def answer(*args, **kw):
        response = _Body(payload)
        response.headers = headers
        return response

    monkeypatch.setattr(runtime.urllib.request, "urlopen", answer)
    if held is None:    # a server that gives no size is refused before anything is written
        with pytest.raises(RuntimeError):
            runtime._download("https://example.com/engine", folder / "engine", "0" * 64, print)
        assert not list(folder.iterdir())
        headers["Content-Length"] = str(len(payload))
    with pytest.raises(runtime.DownloadError) as caught:
        if held is None:
            runtime._download("https://example.com/engine", folder / "engine", "0" * 64, print)
        else:
            (folder / "model.gguf").write_bytes(held * len(payload))
            runtime.ensure_model("test-model")
    assert (caught.value.cause, caught.value.needed) == ("disk_full", len(payload))
    assert not list(folder.glob("*.part"))


def _download_fails(cause, monkeypatch, payload):
    if cause == "disk_full":
        monkeypatch.setattr("brindle.disk.free_bytes", lambda path: len(payload) - 1)
    elif cause == "interrupted":
        def refuse(*args, **kw):
            raise urllib.error.URLError("connection reset")

        monkeypatch.setattr(runtime.urllib.request, "urlopen", refuse)
    elif cause == "checksum":
        monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *a, **kw: _Body(b"x" * len(payload)))
    else:
        def full(*args, **kw):
            raise OSError(errno.ENOSPC, "No space left on device")

        monkeypatch.setattr(runtime, "_receive", full)


class _Body(io.BytesIO):
    status, headers = 200, {}

    def read(self, size=-1):
        return super().read(4)


@pytest.fixture
def tiny(machine, monkeypatch):
    """A built-in model of a few bytes."""
    payload = b"pinned model"
    shard = runtime.ModelFile("model.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
    spec = runtime.ModelSpec("test-model", "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", {spec.name: spec})
    return payload, runtime._model_dir(spec) / f"{shard.name}.{shard.sha256}.part"


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
@pytest.mark.parametrize("cause, kept", [
    pytest.param("disk_full", False, marks=pytest.mark.variant("the job carries the disk numbers to the screen")),
    pytest.param("interrupted", False, marks=pytest.mark.variant("a dropped connection is not reported as a fault")),
    pytest.param("checksum", False, marks=pytest.mark.variant("a discarded part is not reported as resumable")),
    pytest.param("write", False, marks=pytest.mark.variant("the disk fills while the file is being written")),
])
def test_a_stopped_download_says_why(repo, tiny, monkeypatch, cause, kept):
    payload, part = tiny
    _download_fails(cause, monkeypatch, payload)
    queued = []
    local_models.start_download(str(repo), "test-model", background=queued.append)
    queued.pop()()
    job = local_models.setup_job()
    assert (job.state, job.cause) == ("failed", "disk_full" if cause == "write" else cause)
    assert (job.free, job.needed) == ((len(payload) - 1, len(payload)) if cause == "disk_full" else (None, None))
    assert part.exists() == kept


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
@pytest.mark.variant("an accepted cancel is not overtaken by a failure that no progress report precedes")
def test_a_failure_after_an_accepted_cancel_ends_cancelled(repo, tiny, monkeypatch):
    """Nothing reports progress between the request and the failure."""
    queued = []

    def refuse(*args, **kw):
        local_models.cancel_job(job.id)
        raise urllib.error.URLError("connection reset")

    monkeypatch.setattr(runtime.urllib.request, "urlopen", refuse)
    job = local_models.start_download(str(repo), "test-model", background=queued.append)
    queued.pop()()
    ended = local_models.setup_job()
    assert (ended.state, ended.code, ended.cause) == ("failed", "cancelled", "cancelled")


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_a_cancelled_download_keeps_what_it_has(repo, tiny, monkeypatch):
    payload, part = tiny
    queued = []

    class Cancelled(_Body):
        def read(self, size=-1):
            local_models.cancel_job(job.id)
            return super().read(size)

    monkeypatch.setattr(runtime.urllib.request, "urlopen", lambda *a, **kw: Cancelled(payload))
    job = local_models.start_download(str(repo), "test-model", background=queued.append)
    queued.pop()()
    ended = local_models.setup_job()
    assert (ended.state, ended.code) == ("failed", "cancelled") and part.stat().st_size
    assert refused(local_models.cancel_job, job.id) == "changed"
    shown = next(m for m in local_models.runtime_models() if m.name == "test-model")
    assert not shown.installed and shown.on_disk      # the "Partly downloaded" row


@pytest.mark.variant("a refused start carries both memory numbers to the job, and a launch can't be cancelled")
def test_a_start_says_how_much_memory_it_needs_and_cannot_be_cancelled_once_launching(repo, machine, monkeypatch):
    offer = local_models.runtime_status(str(repo)).offer
    queued = []
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 1)
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 0.0)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (64 * 2**30, 2**30))
    local_models.start_setup(str(repo), offer.id, background=queued.append)
    queued.pop()()
    job = local_models.setup_job()
    assert (job.code, job.free) == ("memory", 2**30) and job.needed > offer.size

    refusals = []

    def launching(root, *, progress, **kw):
        progress(runtime.Progress("launch"))
        refusals.append(refused(local_models.cancel_job, local_models.setup_job().id))
        return local_setup._ready("m")

    monkeypatch.setattr(local_setup, "setup_runtime", launching)
    local_models.start_setup(str(repo), offer.id, background=queued.append)
    queued.pop()()
    assert refusals == ["not_cancellable"] and local_models.setup_job().state == "done"


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_one_model_is_deleted_while_a_server_runs_on_another(machine, monkeypatch):
    paths = {}
    for name in ("used", "spare"):
        payload = name.encode()
        shard = runtime.ModelFile(f"{name}.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
        paths[name] = runtime.ModelSpec(name, "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", dict(paths))
    for name, spec in paths.items():
        paths[name] = path = runtime._model_dir(spec) / spec.files[0].name
        path.parent.mkdir(parents=True)
        path.write_bytes(name.encode())
    serve._save_started({serve.llama_base_url().removesuffix("/v1"): (os.getpid(), "born")})
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr("brindle.check_share.process_memory", lambda: {os.getpid(): (1, 1, 5000)})
    command = f"/x/llama-server --port 11535 --model {paths['used']} --alias used"
    monkeypatch.setattr(serve, "_command_line", lambda pid: command)
    assert local_models.runtime_status().memory == 5000
    assert {m.name: (m.installed, m.on_disk, m.in_use) for m in local_models.runtime_models()} == {
        "used": (True, 4, True), "spare": (True, 5, False)}
    assert refused(local_models.plan_removal, "used") == refused(local_models.plan_removal) == "running"
    plan = local_models.plan_removal("spare")
    seen, command = command, ""     # what the server runs on can no longer be told
    assert refused(local_models.remove_downloads, plan.id) == "running"
    assert {m.in_use for m in local_models.runtime_models()} == {None}
    command = seen
    local_models.remove_downloads(local_models.plan_removal("spare").id)
    assert paths["used"].exists() and not paths["spare"].exists()


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_policy_keeps_saved_and_downloaded_models_for_removal(tiny, asked, monkeypatch):
    payload, part = tiny
    path = part.with_name("model.gguf")
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    server = local_models.save_server(SERVER)
    local_models.save_model(SERVER, "a", ["light", "medium"])
    access = team_policy.Access(org_id="org", allowed_providers=("claude",))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    # Refused, it can give a task back but take no new one, nor a new context size.
    assert refused(local_models.save_model, SERVER, "a", ["light", "heavy"]) == "policy"
    assert refused(local_models.save_model, SERVER, "a", ["light"], context_tokens=999) == "policy"
    update, rules = config.update_user, config.user_settings()["routing_rules"]
    with monkeypatch.context() as edited:     # another edit takes light back just before the save writes
        edited.setattr(config, "update_user", lambda key, change: (
            update(key, lambda now: {k: v for k, v in now.items() if k != "light"}), update(key, change)))
        assert refused(local_models.save_model, SERVER, "a", ["light"]) == "policy"
    assert "light" not in config.user_settings()["routing_rules"]
    config.set_user("routing_rules", rules)
    assert local_models.save_model(SERVER, "a", ["light"]).sizes == ("light",)
    saved, = local_models.saved_models()
    downloaded, = local_models.runtime_models()
    assert saved.refused and downloaded.refused and downloaded.installed
    access = team_policy.Access(error="policy unavailable")
    assert local_models.saved_models()[0].refused and local_models.runtime_models()[0].refused
    access = team_policy.Access(org_id="org", allowed_providers=("claude",))
    assert refused(local_models.forget_server, server.base_url) == "has_models"
    local_models.forget_model(saved.profile, expected=saved)
    local_models.forget_server(server.base_url)
    local_models.remove_downloads(local_models.plan_removal(downloaded.name).id)
    assert not local_models.saved_models() and not local_models.saved_servers() and not path.exists()
    assert not local_models.runtime_models()


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
def test_removal_deletes_only_the_confirmed_files(machine, monkeypatch):
    payload = b"pinned model"
    shard = runtime.ModelFile("model.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
    spec = runtime.ModelSpec("test-model", "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", {spec.name: spec})
    path = runtime._model_dir(spec) / shard.name
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    monkeypatch.setattr(runtime, "supported", lambda: False)    # cleanup needs no offer
    status = local_models.runtime_status()
    assert status.removable and status.refusal[0] == "unsupported"

    plan = local_models.plan_removal()
    assert (plan.size, plan.files) == (len(payload), 1)
    path.with_name(f"{path.name}.{shard.sha256}.part").write_bytes(b"a download that started since")
    assert refused(local_models.remove_downloads, plan.id) == "changed" and path.exists()

    # Choosing the file as their own once removal has checked for that: one of the two gives way.
    removable, saves = manage._removable, []

    def chosen_after_the_check(files):
        found = removable(files)
        saves.append(refused(local_models.save_runtime_settings, {"model_path": str(path)}))
        return found

    plan = local_models.plan_removal()
    with monkeypatch.context() as racing:
        racing.setattr(manage, "_removable", chosen_after_the_check)
        local_models.remove_downloads(plan.id)
    assert saves == ["busy"] and not path.exists() and local_models.runtime_settings().model_path is None

    path.write_bytes(payload)
    old, plan = local_models.plan_removal(), local_models.plan_removal()
    assert refused(local_models.remove_downloads, old.id) == "changed"
    host = serve.llama_base_url().removesuffix("/v1")
    serve._save_started({host: (os.getpid(), "born")})
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    assert refused(local_models.remove_downloads, plan.id) == "running" and path.exists()
    serve._save_started({})
    local_models.remove_downloads(local_models.plan_removal().id)
    assert not path.exists() and not local_models.runtime_status().removable


def test_unsupported_runtime_does_not_identify_or_look_up_a_file(repo, monkeypatch):
    weights = repo / "mine.gguf"
    weights.write_bytes(b"weights")
    config.set_user("local_runtime_model_path", str(weights))
    monkeypatch.setattr(runtime, "supported", lambda: False)
    monkeypatch.setattr(runtime, "_root", lambda: pytest.fail("accessed runtime records"))
    assert runtime.model_file_id(weights) is None
    assert refused(local_models.start_identify) == "unsupported"
    with pytest.raises(RuntimeError):
        runtime.register_model_file(weights)


@pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")
@pytest.mark.parametrize("cancel_before_commit", [
    pytest.param(False, id="commit", marks=pytest.mark.variant(
        "a finished identify job must publish the path and file ID together in the model response")),
    pytest.param(True, id="cancel", marks=pytest.mark.variant(
        "cancellation before committing identification must leave the model without a file ID")),
])
def test_the_identify_job_returns_the_own_files_id_and_the_row_shows_it(repo, machine, cancel_before_commit):
    from brindle.daemon.routes_local_models import runtime_models

    weights, adapter = repo / "mine.gguf", repo / "adapter.gguf"
    weights.write_bytes(b"weights")
    adapter.write_bytes(b"adapter")
    local_models.save_runtime_settings({"model_path": str(weights), "lora_path": str(adapter)})
    adapter.unlink()    # the model can't be launched now, but its file can still be named
    custom = lambda: next(m for m in local_models.runtime_models() if m.name == runtime.CUSTOM_MODEL)  # noqa: E731
    assert custom().file_id is None
    queued, told = [], []
    cancellations = []

    def changed(job):
        told.append(job)
        if cancel_before_commit and job.phase == "verify" and job.state == "running" and not cancellations:
            cancellations.append(local_models.cancel_job(job.id).id)
        elif not cancel_before_commit and job.phase == "install" and job.state == "running":
            cancellations.append((runtime.model_file_id(weights), refused(local_models.cancel_job, job.id)))

    job = local_models.start_identify(on_change=changed, background=queued.append)
    assert (job.kind, job.state) == ("identify", "running")
    queued.pop()()
    if cancel_before_commit:
        assert cancellations == [job.id]
        assert local_models.setup_job().code == "cancelled" and custom().file_id is None
        assert "download" not in local_models.setup_job().reason.lower()
        return
    assert cancellations == [(None, "not_cancellable")]
    expected = "gguf-" + hashlib.sha256(b"weights").hexdigest()
    assert (local_models.setup_job().state, local_models.setup_job().file_id) == ("done", expected)
    row = next(row for row in runtime_models(None, {}, {})["models"] if row["name"] == runtime.CUSTOM_MODEL)
    assert told[-1].file_id == expected
    assert (row["path"], row["file_id"]) == (str(weights), expected)


@pytest.mark.skipif(sys.platform == "win32", reason="The file-id record reader is POSIX-only")
@pytest.mark.parametrize("retarget", [
    False,
    pytest.param(True, marks=[
        pytest.mark.skipif(sys.platform == "win32", reason="Creating symlinks can require privileges"),
        pytest.mark.variant("retargeting the configured symlink must preserve the selected file's record"),
    ]),
])
def test_identifying_a_previous_selection_preserves_the_selected_files_id(repo, machine, retarget):
    first, selected = repo / "a.gguf", repo / "b.gguf"
    first.write_bytes(b"A")
    selected.write_bytes(b"B")
    local_models.save_runtime_settings({"model_path": str(selected)})
    local_models.start_identify(background=lambda run: run())
    selected_id = local_models.setup_job().file_id
    assert selected_id
    choice = first
    if retarget:
        choice = repo / "choice.gguf"
        choice.symlink_to(first)
    local_models.save_runtime_settings({"model_path": str(choice)})

    def changed(job):
        if job.phase == "install" and job.state == "running":
            if retarget:
                choice.unlink()
                choice.symlink_to(selected)
            else:
                local_models.save_runtime_settings({"model_path": str(selected)})

    local_models.start_identify(on_change=changed, background=lambda run: run())
    custom = next(m for m in local_models.runtime_models() if m.name == runtime.CUSTOM_MODEL)
    assert custom.file_id == selected_id
    assert local_models.setup_job().state == "failed"
    assert local_models.setup_job().file_id is None
    if not retarget:
        assert local_models.setup_job().code == "changed"


@pytest.mark.variant("the identify request carries a file selection that can already be stale")
@pytest.mark.parametrize("running, stale", [
    (False, True),
    pytest.param(True, True, marks=pytest.mark.variant("a running identify job must not satisfy a stale request")),
    pytest.param(True, False, marks=pytest.mark.variant("a current request must not reuse a job for the previous file")),
])
def test_identify_refuses_stale_selection(repo, machine, monkeypatch, running, stale):
    from test_daemon_actions import _send

    first, selected = repo / "a.gguf", repo / "b.gguf"
    first.write_bytes(b"A")
    selected.write_bytes(b"B")
    local_models.save_runtime_settings({"model_path": str(selected if stale else first)})
    queued = []
    start = local_models._start

    def queue(kind, model, run, allow, on_change, background, **kwargs):
        return start(kind, model, run, allow, on_change, queued.append, **kwargs)

    monkeypatch.setattr(local_models, "_start", queue)
    job = local_models.start_identify() if running else None
    if not stale:
        local_models.save_runtime_settings({"model_path": str(selected)})
    status, body = _send("POST", "/v1/local-models/runtime/identify", {"path": str(first if stale else selected)})
    assert status == 409 and body["error"]["code"] == "changed"
    assert local_models.setup_job() == job
    assert len(queued) == int(running)


def test_remove_own_model_through_the_settings_route_with_an_invalid_adapter(repo):
    from test_daemon_actions import _send

    weights, adapter = repo / "mine.gguf", repo / "missing.gguf"
    weights.write_bytes(b"weights")
    config.set_user("local_runtime_model_path", str(weights))
    config.set_user("local_runtime_lora_path", str(adapter))

    body = {"changes": {"model_path": None}, "expected": {"model_path": str(weights)}}
    code, out = _send("PUT", "/v1/local-models/runtime/settings", body)
    assert code == 200 and out["model_path"] is None
    assert out["lora_path"] == str(adapter) and out["problem"] and weights.exists()


def test_a_removed_custom_model_still_lists_its_tasks_to_take_back(repo, machine):
    config.set_user("routing_light", f"local-brindle-{runtime.CUSTOM_MODEL.removesuffix('-gguf')}")
    custom = next(m for m in local_models.runtime_models() if m.name == runtime.CUSTOM_MODEL)
    assert custom.assigned == ("light",)


def test_custom_file_removed_during_selection_keeps_inventory(repo, machine, monkeypatch):
    weights = repo / "mine.gguf"
    weights.write_bytes(b"weights")
    config.set_user("local_runtime_model_path", str(weights))
    read_id = runtime.model_file_id
    reads = []

    def remove_during_selection(path):
        file_id = read_id(path)
        reads.append(path)
        if len(reads) == 2:
            weights.unlink()
        return file_id

    monkeypatch.setattr(runtime, "model_file_id", remove_during_selection)
    rows = {row.name: row for row in local_models.runtime_models()}
    assert rows.keys() == {*runtime.MODELS, runtime.CUSTOM_MODEL}
    assert rows[runtime.CUSTOM_MODEL].on_disk is None
    assert not weights.exists()
