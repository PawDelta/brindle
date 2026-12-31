import io
import os
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest

from brindle import local_setup
from brindle.config import RepoConfig
from brindle.native import client, runner, runtime, serve
from brindle.native.client import Client
from brindle.profiles import Profile


@pytest.fixture(autouse=True)
def no_file_cache(monkeypatch):
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 0.0)


@pytest.mark.variant("Regression: reclaimable file cache must count toward memory")
def test_llama_admits_a_model_that_fits_once_file_cache_is_dropped(monkeypatch):
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 9)
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 40)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (64 * 2**30, 9 * 2**30))
    monkeypatch.setitem(runtime.MODELS, "tiny", runtime.ModelSpec(
        "tiny", "repo", "rev", (runtime.ModelFile("tiny.gguf", "sha", 17 * 2**30),), 0))
    assert local_setup.endpoint_memory_problem(serve.llama_base_url(), "tiny") is None


def test_llama_server_lifecycle(tmp_path, monkeypatch, db):
    host = f"http://127.0.0.1:{runtime.PORT}"
    profile = Profile("local", "", "native", "", base_url=host + "/v1",
                      model="tiny", context_tokens=8192)
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(serve, "list_profiles", lambda root: [profile])
    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    monkeypatch.setattr(runtime, "engine_path", lambda: tmp_path / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: tmp_path / "tiny.gguf")
    monkeypatch.setitem(runtime.MODELS, "tiny", runtime.ModelSpec(
        "tiny", "repo", "rev", (runtime.ModelFile("tiny.gguf", "sha", 2**30),), 0))
    monkeypatch.setattr("brindle.local_setup.free_memory_gb", lambda: 12)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 16)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (16 * 2**30, 12 * 2**30))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    launched = []
    online = True

    def start(argv, **kw):
        launched.append(argv)
        return SimpleNamespace(pid=4242, poll=lambda: None)

    def open_url(request, **kw):
        if not launched or not online:
            raise urllib.error.URLError("connection refused")
        argv = launched[0]
        key_file = Path(argv[argv.index("--api-key-file") + 1])
        key = key_file.read_text().strip()
        if os.name != "nt":
            assert not key_file.stat().st_mode & 0o077
        assert request.get_header("Authorization") == f"Bearer {key}"
        assert key not in argv
        return io.BytesIO(b'{"data": [{"id": "tiny"}]}')

    monkeypatch.setattr(serve.spawn, "start", start)
    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    assert serve.needed(None, RepoConfig())
    with monkeypatch.context() as unknown:      # a server brindle couldn't identify couldn't be stopped
        ended = []
        unknown.setattr("brindle.procs.birth_of", lambda pid, **kw: None)
        unknown.setattr(serve.spawn, "start", lambda argv, **kw: SimpleNamespace(
            pid=4242, poll=lambda: None, terminate=lambda: ended.append(True)))
        serve.ensure(None, RepoConfig())
        assert ended == [True] and serve.started_servers() == {}
    cfg = RepoConfig(local_runtime_context_tokens=4096, local_runtime_parallel=2)
    serve.ensure(None, cfg)
    serve.ensure(None, cfg)
    argv, = launched
    assert argv[argv.index("--ctx-size") + 1] == "24576"
    assert argv[argv.index("--parallel") + 1] == "2"
    assert serve.started_servers() == {host: 4242}
    endpoint = runner.endpoint_for(profile)
    assert serve.llama_key() not in repr(endpoint)
    assert Client(endpoint)._post({}) == {"data": [{"id": "tiny"}]}
    online = False
    serve.ensure(None, RepoConfig(), parallel=2)
    assert len(launched) == 1
    monkeypatch.setattr(serve.pidctl, "WINDOWS", True)
    monkeypatch.setattr(serve.pidctl, "windows_command_line",
                        lambda pid: (0, '"' + argv[0] + '" ' + " ".join(argv[1:])))
    monkeypatch.setattr("brindle.procs.alive", lambda pid: False)
    live = {host}
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: live)
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    assert serve.stop_unused(db) == []
    live.clear()
    serve.stop_unused(db)
    assert stopped == [4242]
    assert serve.started_servers() == {}


def test_client_rejects_malformed_endpoint_before_sending(monkeypatch):
    endpoint = client.Endpoint("http://localhost:bad/v1", "model")
    monkeypatch.setattr(Client, "_post", lambda *args, **kw: pytest.fail("sent to a malformed endpoint"))
    with pytest.raises(client.ClientError):
        Client(endpoint).complete(None, [], [])


def test_llama_admits_two_models_without_spending_loaded_weights_as_cache(repo, monkeypatch, db):
    small, large = runtime.SMALL_MODEL, runtime.PREFERRED_MODEL
    servers = [serve.Server(serve.llama_base_url(name).removesuffix("/v1"), models=[name])
               for name in (small, large)]
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: repo / f"{name}.gguf")
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 40)
    free = 24
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: free)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (40 * 2**30, free * 2**30))
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 40)
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    launched = {}
    ready = set()

    def start(argv, **kwargs):
        port = int(argv[argv.index("--port") + 1])
        launched[port] = (argv, 4242 + len(launched))
        return SimpleNamespace(pid=launched[port][1])

    def open_url(request, **kwargs):
        port = urlsplit(request.full_url).port
        if port not in launched:
            raise urllib.error.URLError("connection refused")
        if port not in ready:
            raise urllib.error.HTTPError(request.full_url, 503, "loading", {}, None)
        argv, _ = launched[port]
        alias = argv[argv.index("--alias") + 1]
        assert request.get_header("Authorization") == f"Bearer {serve.llama_key()}"
        if request.full_url.endswith("/props"):
            context = argv[argv.index("--ctx-size") + 1]
            return io.BytesIO(f'{{"default_generation_settings": {{"n_ctx": {context}}}}}'.encode())
        return io.BytesIO(f'{{"data": [{{"id": "{alias}"}}]}}'.encode())

    monkeypatch.setattr(serve.spawn, "start", start)
    monkeypatch.setattr(client, "_opener", lambda **kwargs: SimpleNamespace(open=open_url))
    first, second = servers
    def launch(server):
        context = 8192 if server is first else 4096
        return serve.start_llama(server, context_tokens=context, parallel=1, repo_root=None)

    launch(first)
    original_key = serve.llama_key()
    with pytest.raises(ValueError):
        launch(second)
    assert len(serve.started_servers()) == 1
    ready.update(launched)
    free = 23
    with pytest.raises(ValueError):
        launch(second)
    assert len(launched) == 1
    free = 28
    launch(second)
    assert serve.llama_key() == original_key
    ready.update(launched)
    assert all(serve.reachable(server, require_model=True) and launch(server) is None for server in servers)
    assert set(serve.started_servers()) == {server.host for server in servers}
    assert [serve.llama_prompt_budget(32000, base_url=server.endpoint.base_url) for server in servers] == [8192, 4096]

    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    stopped = []
    lingering = {serve.started_servers()[second.host]}
    monkeypatch.setattr("brindle.procs.alive", lingering.__contains__)
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    serve.stop_unused(db)
    assert len(stopped) == 2 and set(serve.started_servers()) == {second.host}
    lingering.clear()
    serve.stop_unused(db)
    assert not serve.started_servers()
    launched.clear()
    ready.clear()
    launch(first)
    assert serve.llama_key() != original_key


def test_llama_refuses_launch_beside_a_server_with_unknown_memory(repo, monkeypatch):
    host = serve.llama_base_url(runtime.SMALL_MODEL).removesuffix("/v1")
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(host, 4242)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 48)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (64 * 2**30, 48 * 2**30))
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: repo / f"{name}.gguf")

    def unexpected_launch(*args, **kwargs):
        pytest.fail("a launch with unknown reserved memory must be refused")

    monkeypatch.setattr(serve.spawn, "start", unexpected_launch)
    candidate = serve.Server(serve.llama_base_url().removesuffix("/v1"), models=[runtime.PREFERRED_MODEL])
    with pytest.raises(ValueError):
        serve.start_llama(candidate, context_tokens=4096, parallel=1, repo_root=None)
    assert serve.started_servers() == {host: 4242}


@pytest.mark.parametrize(("known_model", "free"), [
    pytest.param(True, 5, marks=pytest.mark.variant("Every shard counts toward the size")),
    pytest.param(False, 6, marks=pytest.mark.variant("An unknown model is refused")),
    pytest.param(True, float("nan"), marks=pytest.mark.variant("Unreadable free memory is refused")),
])
def test_llama_admission_checks_model_size_and_available_memory(monkeypatch, known_model, free):
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: free)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (16 * 2**30, free * 2**30))
    model = runtime.ModelSpec("tiny", "repo", "rev", (
        runtime.ModelFile("first.gguf", "sha", 2**30),
        runtime.ModelFile("second.gguf", "sha", 2**30),
    ), 0)
    monkeypatch.setattr(runtime, "MODELS", {"tiny": model} if known_model else {})
    problem = local_setup.endpoint_memory_problem(serve.llama_base_url(), "tiny", ollama=False)
    assert problem is not None


def test_llama_http_error_redacts_the_key(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(serve.llama_base_url().removesuffix("/v1"), 4242)
    key = "a" * 64
    monkeypatch.setattr(serve, "llama_key", lambda: key)

    def reject(request, **kw):
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data": [{"id": "tiny"}]}')
        body = io.BytesIO(request.get_header("Authorization").encode())
        raise urllib.error.HTTPError(request.full_url, 400, "bad request", {}, body)

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=reject))
    endpoint = client.Endpoint(serve.llama_base_url(), "tiny")
    with pytest.raises(client.ClientError) as error:
        Client(endpoint)._post({})
    assert error.value.status == 400
    assert key not in str(error.value) and key not in error.value.body


def test_resident_llama_model_counts_only_for_the_recorded_process(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 7)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (32 * 2**30, 7 * 2**30))
    monkeypatch.setitem(runtime.MODELS, "tiny", runtime.ModelSpec(
        "tiny", "repo", "rev", (runtime.ModelFile("tiny.gguf", "sha", 17 * 2**30),), 0))
    birth = "born"
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: birth)
    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(
        open=lambda request, **kw: io.BytesIO(b'{"data": [{"id": "tiny"}]}')))
    base = serve.llama_base_url()
    serve.record_started(base.removesuffix("/v1"), 4242)
    assert local_setup.endpoint_memory_problem(base, "tiny") is None
    birth = "reused"
    assert local_setup.endpoint_memory_problem(base, "tiny") is not None


def test_llama_rejects_a_different_served_alias_without_replacing_the_server(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(serve.llama_base_url().removesuffix("/v1"), 4242)
    loading = True
    sent = []

    def open_url(request, **kw):
        if request.get_method() == "POST":
            sent.append(request)
        if loading:
            raise urllib.error.HTTPError(request.full_url, 503, "loading", {}, None)
        return io.BytesIO(b'{"data": [{"id": "tiny:other"}]}')

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    launches = []
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kw: launches.append(args))
    base = serve.llama_base_url()
    server = serve.Server(base.removesuffix("/v1"), models=["tiny"])
    assert serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None) is None
    loading = False
    with pytest.raises(ValueError):
        serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)
    with pytest.raises(client.ClientError):
        Client(client.Endpoint(base, "tiny"))._post({})
    assert not launches and not sent


@pytest.mark.variant("a direct caller must check its actual profile when no runtime catalog pick exists")
def test_llama_launch_checks_actual_non_catalog_profile(tmp_path, monkeypatch):
    from brindle.pro import team_policy

    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "engine_path", lambda: tmp_path / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: tmp_path / "tiny.gguf")
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(allowed_profiles=("dev.tiny",)))
    launches = []
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kwargs: launches.append(args))
    monkeypatch.setitem(runtime.MODELS, "tiny", runtime.ModelSpec(
        "tiny", "repo", "rev", (runtime.ModelFile("tiny.gguf", "sha", 2**30),), 0))

    server = serve.Server(serve.llama_base_url("tiny").removesuffix("/v1"), models=["tiny"],
                          profiles=["review.tiny"])
    with pytest.raises(ValueError, match="organization's policy"):
        serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)
    assert not launches


@pytest.mark.variant("detached ensure must apply the same current policy guard as foreground setup")
def test_detached_ensure_refuses_policy_change_at_launch(tmp_path, monkeypatch):
    from brindle.config import RepoConfig
    from brindle.pro import team_policy

    model = runtime.PREFERRED_MODEL
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(serve, "local_servers", lambda root: [
        serve.Server(serve.llama_base_url(model).removesuffix("/v1"), models=[model])])
    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "engine_path", lambda: tmp_path / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: tmp_path / f"{name}.gguf")
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(error="policy unavailable"))
    launches = []
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kwargs: launches.append(args))

    lines = serve.ensure(None, RepoConfig())
    assert not launches
    assert any("policy unavailable" in line for line in lines)


@pytest.mark.variant("a developer profile may start when the same server also has a denied review profile")
def test_detached_ensure_allows_any_policy_allowed_server_profile(tmp_path, monkeypatch):
    from brindle.config import RepoConfig
    from brindle.pro import team_policy

    model = runtime.PREFERRED_MODEL
    server = serve.Server(serve.llama_base_url(model).removesuffix("/v1"), models=[model],
                          profiles=[f"dev.{model}", f"review.{model}"])
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(serve, "local_servers", lambda root: [server])
    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "engine_path", lambda: tmp_path / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda name: tmp_path / f"{name}.gguf")
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(
        allowed_profiles=(f"dev.{model}",)))
    launches = []
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kwargs: launches.append(args)
                        or SimpleNamespace(pid=4242, poll=lambda: None))
    monkeypatch.setattr(serve, "_record_started", lambda *args, **kwargs: None)
    monkeypatch.setattr(serve, "wait_reachable", lambda *args, **kwargs: True)

    lines = serve.ensure(str(tmp_path), RepoConfig())
    assert launches
    assert any("started llama-server" in line for line in lines)


def test_llama_sends_the_request_after_the_model_finishes_loading(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(serve.llama_base_url().removesuffix("/v1"), 4242)
    calls = []
    backoffs = []

    def open_url(request, **kw):
        calls.append(request.get_method())
        if not backoffs:
            raise urllib.error.HTTPError(request.full_url, 503, "loading", {}, None)
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data": [{"id": "tiny"}]}')
        return io.BytesIO(b'{"choices": [{"message": {"content": "ready"}}]}')

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    endpoint = client.Endpoint(serve.llama_base_url(), "tiny")
    reply = Client(endpoint, backoffs.append).complete(None, [], [])
    assert reply.text == "ready"
    assert calls == ["GET", "GET", "POST"]
    assert backoffs


@pytest.mark.variant("A reserved listener without a matching recorded PID must not receive credentials or prompts")
def test_unowned_llama_listener_never_receives_credentials_or_prompt(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "not-recorded")
    calls = []
    monkeypatch.setattr(serve, "llama_key", lambda: "a" * 64)
    def answer(request, **opts):
        calls.append(request)
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data": [{"id": "tiny"}]}')
        return io.BytesIO(b'{"choices": []}')

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=answer))
    endpoint = client.Endpoint(serve.llama_base_url(), "tiny")

    with pytest.raises(client.ClientError, match="unowned"):
        Client(endpoint)._post({"prompt": "private prompt"})
    assert len(calls) == 1
    assert calls[0].get_method() == "GET"
    assert calls[0].get_header("Authorization") is None and calls[0].data is None


@pytest.mark.variant("An owned server that is briefly unavailable must allow a later request attempt")
def test_llama_retries_when_owned_server_is_down(tmp_path, monkeypatch):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(serve.llama_base_url().removesuffix("/v1"), 4242)
    calls = []

    def open_url(request, **kwargs):
        calls.append(request.get_method())
        if len(calls) == 1:
            raise urllib.error.URLError("connection refused")
        if request.get_method() == "GET":
            return io.BytesIO(b'{"data": [{"id": "tiny"}]}')
        return io.BytesIO(b"{}")

    monkeypatch.setattr(client, "_opener", lambda **kwargs: SimpleNamespace(open=open_url))
    endpoint = client.Endpoint(serve.llama_base_url(), "tiny", retries=1)
    assert Client(endpoint)._post({}) == {}
    assert calls == ["GET", "GET", "POST"]


@pytest.mark.variant("Regression: without the app's launch starting it, assigned tasks silently went to a hosted model")
def test_an_app_chat_brings_back_the_managed_server(tmp_path, monkeypatch):
    import threading

    from brindle.service import sessions

    model = runtime.PREFERRED_MODEL
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr(serve, "local_servers", lambda root: [
        serve.Server(serve.llama_base_url(model).removesuffix("/v1"), models=[model], profiles=[f"dev.{model}"])])
    monkeypatch.setattr(serve.runtime, "selection", lambda *args, **kwargs: None)
    started = threading.Event()
    monkeypatch.setattr(serve, "start_llama", lambda *args, **kwargs: started.set())
    monkeypatch.setattr(sessions.agents, "spawn", lambda *args, **kwargs: None)

    sessions.launch(None, SimpleNamespace(repo_root=str(tmp_path)))
    assert started.wait(5)


@pytest.mark.variant("Regression: ollama serve was started on a saved or well-known port of another model server")
def test_another_servers_port_is_never_handed_to_ollama(monkeypatch):
    from brindle.config import RepoConfig

    monkeypatch.setattr(serve, "local_servers", lambda root: [
        serve.Server(f"http://127.0.0.1:{port}", models=["m"]) for port in (1234, 8080)]
        + [serve.Server("http://127.0.0.1:8000", models=["m"], profiles=["dev.local-m-8000"])])
    monkeypatch.setattr(serve, "ollama_available", lambda: True)
    monkeypatch.setattr(serve, "reachable", lambda *args, **kwargs: False)
    monkeypatch.setattr(serve, "start_ollama", lambda *args, **kwargs: pytest.fail("took another server's port"))

    assert serve.needed(None, RepoConfig()) == []
    assert serve.ensure(None, RepoConfig()) == []
