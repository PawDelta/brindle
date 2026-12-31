import io
import sys
import urllib.error
from types import SimpleNamespace

import pytest

from brindle import config, local_setup, picker, profiles, worker_models
from brindle.config import load_repo_config, set_repo, set_user, user_settings
from brindle.db import Agent, Workspace
from brindle.native import client, runner, runtime, serve
from brindle.pro import team_policy


def test_picker_sets_up_the_runtime_before_saving_routing(db, repo, monkeypatch):
    root = str(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 40)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (64 * 2**30, 40 * 2**30))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    acc = team_policy.Access()
    monkeypatch.setattr(team_policy, "access", lambda root: acc)
    set_user("local_runtime_context_tokens", 8192)
    set_user("local_runtime_parallel", 2)

    launched = []
    online = False
    models = b'{"data": [{"id": "qwen3.8-27b"}]}'
    weights = []
    swept = []

    def start(argv, **kw):
        nonlocal online
        online = True
        launched.append(argv)
        return SimpleNamespace(pid=4242, poll=lambda: None)

    def open_url(request, **kw):
        if not online:
            raise urllib.error.URLError("connection refused")
        return io.BytesIO(models)

    def download_engine(say):
        if not failed:
            failed.append(True)
            raise OSError("download failed")
        return repo / "llama-server"

    def download_weights(model, say, **kw):
        weights.append(model)
        set_repo(repo, "local_runtime_context_tokens", 4096)
        update_user("routing_light", lambda _: "claude-haiku")
        return repo / "weights.gguf"

    monkeypatch.setattr(runtime, "ensure_engine", download_engine)
    monkeypatch.setattr(runtime, "ensure_model", download_weights)
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda model: repo / "weights.gguf")
    monkeypatch.setattr(serve.spawn, "start", start)
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    monkeypatch.setattr(serve, "_stop_group", lambda *args: True)
    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    update_user = config.update_user

    def save_after_sweep(*args, **kw):
        swept.append((serve.started_servers(), serve.stop_unused(db)))
        return update_user(*args, **kw)

    monkeypatch.setattr(config, "update_user", save_after_sweep)
    assert not any(serve.is_llama(s.host) for s in serve.local_servers(root))
    picks = worker_models.offered(acc, "light", root)
    ordered = [m.id for how in worker_models.HOW for m in picks if m.how == how]
    choice = str(ordered.index(runtime.PICK_ID) + 1)
    output = []
    failed = []

    def pick(agree=True):
        keys = iter(("1", choice, "q"))
        picker.workers_screen(acc, key=lambda: next(keys), is_ready=lambda m: False, echo=output.append,
                              runtime_confirm=lambda prompt: agree)

    pick(agree=False)
    assert not failed and not launched      # nothing is downloaded without a yes
    pick()
    assert not launched and not user_settings().get("routing_light")
    assert any(line.startswith("✗") for line in output)
    pick()
    assert user_settings()["routing_light"] == "claude-haiku"
    host = serve.llama_base_url().removesuffix("/v1")
    assert swept == [({host: 4242}, [])]
    pick()
    assert weights == [runtime.PREFERRED_MODEL]
    assert user_settings()["routing_light"] == runtime.PICK_ID
    assert load_repo_config(root).routing["light"] == [runtime.DEVELOPER_PROFILE]
    server, = [s for s in serve.local_servers(root) if serve.is_llama(s.host)]
    assert server.models == [runtime.PREFERRED_MODEL]
    argv, = launched
    assert argv[argv.index("--ctx-size") + 1] == "24576"
    assert argv[argv.index("--parallel") + 1] == "2"

    models = b'{"data": [{"id": "another-model"}]}'
    result = local_setup.setup_runtime(root)
    assert result.fallback and result.reason and weights == [runtime.PREFERRED_MODEL]
    online = False
    for name in runtime.PROFILES:
        profile = profiles.load_profile(name, root)
        fallback = profiles.local_fallback(profile, root)
        assert fallback and profiles.load_profile(fallback, root).provider != "native"
    serve.ensure(root, load_repo_config(root))
    assert len(launched) == 1  # a recorded live server is never replaced
    set_user("routing_light", None)
    assert not any(serve.is_llama(s.host) for s in serve.local_servers(root))
    set_repo(repo, "review_profile", runtime.REVIEWER_PROFILE)
    assert any(serve.is_llama(s.host) for s in serve.local_servers(root))


@pytest.mark.parametrize("path", [
    "setup",
    pytest.param("wait", marks=pytest.mark.variant("warmup must reject a still-answering failed server")),
    pytest.param("request", marks=pytest.mark.variant("the client must withhold a prompt after verification fails")),
])
def test_setup_refuses_owned_server_with_failed_identity_check(repo, monkeypatch, path):
    model = runtime.CUSTOM_MODEL
    weights = repo / "own.gguf"
    weights.write_bytes(b"weights")
    set_user("local_runtime_model_path", str(weights))
    host = serve.llama_base_url(model).removesuffix("/v1")
    access = team_policy.Access(org_id="acme", allowed_providers=("brindle-local",), allowed_models=(model,))
    monkeypatch.setattr(team_policy, "access", lambda root: access)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    alias = runtime.selection(model).alias
    monkeypatch.setattr(runner, "llama_status", lambda endpoint, seconds: (True, endpoint.model == alias))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve._record_started(host, 4242, alias=alias, identified=True)
    server = serve.Server(host, models=[model])
    assert local_setup.setup_runtime(str(repo), model=model).ready
    # The verifier has marked the record, but the server still answers while shutdown is blocked.
    serve._save_started(serve._records(), launch=(host, {"verification_failed": True}))
    if path == "request":
        monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=lambda req, **kw: io.BytesIO(b"{}")))
        with pytest.raises(client.ClientError, match="failed its file identity check"):
            client.Client(server.endpoint)._post({})
    elif path == "wait":
        with pytest.raises(serve.LaunchDenied) as failure:
            serve.wait_reachable(server)
        assert failure.value.code == "policy"
    else:
        result = local_setup.setup_runtime(str(repo), model=model)
        assert not result.ready and result.fallback and result.code == "policy"
        assert "failed its file identity check" in result.reason


@pytest.mark.variant("the picker must recheck org policy at Popen after downloads finish")
def test_picker_runtime_launch_rechecks_policy_after_download(repo, monkeypatch):
    root = str(repo)
    monkeypatch.chdir(repo)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(runtime, "ensure_engine", lambda say: repo / "llama-server")
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda model: repo / "weights.gguf")
    acc = team_policy.Access()
    monkeypatch.setattr(team_policy, "access", lambda repo_root: acc)
    launches = []
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kwargs: launches.append(args))

    def download(model, say, **kw):
        nonlocal acc
        acc = team_policy.Access(error="policy changed during download")
        return repo / "weights.gguf"

    monkeypatch.setattr(runtime, "ensure_model", download)
    ordered = [m.id for how in worker_models.HOW for m in worker_models.offered(acc, "light", root) if m.how == how]
    choice = str(ordered.index(runtime.PICK_ID) + 1)
    keys = iter(("1", choice, "q"))
    output = []

    picker.workers_screen(acc, key=lambda: next(keys), is_ready=lambda model: False, echo=output.append,
                          runtime_confirm=lambda prompt: True)

    assert not launches
    assert not user_settings().get("routing_light")
    assert any("policy changed during download" in line for line in output)


def test_runtime_rejects_insufficient_memory_before_download(repo, monkeypatch):
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 8)

    def unexpected_download(say):
        raise AssertionError("a model cannot fit")

    monkeypatch.setattr(runtime, "ensure_engine", unexpected_download)
    result = local_setup.setup_runtime(repo)
    assert not result and result.fallback and result.reason

    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 32)
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 24)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (32 * 2**30, 24 * 2**30))
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 0)
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    result = local_setup.setup_runtime(repo)
    assert not result and result.code == "memory"


@pytest.mark.variant("Direct callers depend on the setup lock without the picker's outer lock")
def test_direct_setup_protects_the_recorded_server_while_it_loads(db, repo, monkeypatch):
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runtime, "ensure_engine", lambda say: repo / "llama-server")
    monkeypatch.setattr(runtime, "ensure_model", lambda model, say, **kw: repo / "weights.gguf")
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    monkeypatch.setattr(serve, "_stop_group", lambda *args: True)
    monkeypatch.setattr("brindle.procs.alive", lambda pid: False)   # the fake pid may belong to a real process
    host = serve.llama_base_url().removesuffix("/v1")

    def start(server, **kw):
        serve.record_started(server.host, 4242)
        return SimpleNamespace(pid=4242)

    def finish_loading(*args, **kw):
        assert serve.started_servers() == {host: 4242}
        serve.stop_unused(db)
        return serve.started_servers() == {host: 4242}

    monkeypatch.setattr(serve, "start_llama", start)
    monkeypatch.setattr(serve, "wait_reachable", finish_loading)
    assert local_setup.setup_runtime(repo)
    serve.stop_unused(db)
    assert not serve.started_servers()


def test_setup_reuses_a_loading_server_without_budgeting_for_a_second_copy(repo, monkeypatch):
    model = runtime.PREFERRED_MODEL
    host = serve.llama_base_url(model).removesuffix("/v1")
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 30)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (64 * 2**30, 30 * 2**30))
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kwargs: "born")
    monkeypatch.setattr(runtime, "ensure_engine", lambda say: repo / "llama-server")
    monkeypatch.setattr(runtime, "ensure_model", lambda name, say, **kw: repo / "weights.gguf")
    with serve.filelock.locked(serve._server_lock()):
        serve._record_started(host, 4242, memory=23 * 2**30, alias=model)

    loading = iter((True, True, False))

    def open_url(request, **kwargs):
        if next(loading):
            raise urllib.error.HTTPError(request.full_url, 503, "loading", {}, None)
        return io.BytesIO(f'{{"data": [{{"id": "{model}"}}]}}'.encode())

    def unexpected_launch(*args, **kwargs):
        pytest.fail("setup should reuse the existing model server")

    monkeypatch.setattr(client, "_opener", lambda **kwargs: SimpleNamespace(open=open_url))
    monkeypatch.setattr(serve.spawn, "start", unexpected_launch)
    assert local_setup.setup_runtime(repo)
    assert serve.started_servers() == {host: 4242}


def test_runner_caps_prompt_budget_at_the_live_slot_size(db, repo, monkeypatch):
    root = str(repo)
    set_repo(repo, "local_runtime_context_tokens", 64_000)
    db.add_workspace(Workspace("ws", root, "feature", "worktree", "feature", None, root, None, "", 0))
    db.add_agent(Agent("worker", "ws", runtime.DEVELOPER_PROFILE, "native", None, "assign", "idle", "", "reported", 0))
    monkeypatch.setattr("brindle.agents._profile_for", lambda *args: profiles.load_profile(runtime.DEVELOPER_PROFILE))
    monkeypatch.setattr("brindle.agents._check_launch_model", lambda *args: None)

    windows = iter((None, 40_192, 24_192))

    def open_url(request, **kw):
        assert request.full_url == serve.llama_base_url().removesuffix("/v1") + "/props"
        window = next(windows)
        if window is None:
            raise urllib.error.HTTPError(request.full_url, 503, "loading", {}, None)
        return io.BytesIO(f'{{"default_generation_settings": {{"n_ctx": {window}}}}}'.encode())

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    monkeypatch.setattr(serve, "_wait_for", lambda check, *args: check() or check())
    stops = iter(("length", "stop"))
    monkeypatch.setattr(client.Client, "complete",
                        lambda *a, **kw: client.Reply(text="Task response", tool_calls=[], stop_reason=next(stops)))
    budget = serve.llama_prompt_budget
    budgets = []

    def record_budget(requested, **kw):
        result = budget(requested, **kw)
        budgets.append(result)
        return result

    monkeypatch.setattr(serve, "llama_prompt_budget", record_budget)
    assert runner.run_native(db, "worker", exit_when_idle=True) == 0
    assert not budgets
    db.enqueue("worker", "First task", None)
    assert runner.run_native(db, "worker", exit_when_idle=True) == 0
    assert budgets == [32_000, 16_000]
    assert db.pending_count("worker") == 0


@pytest.mark.parametrize("status", [None, 401])
def test_context_probe_keeps_credential_failures_distinct(tmp_path, monkeypatch, status):
    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    serve.record_started(serve.llama_base_url().removesuffix("/v1"), 4242)
    if status is None:
        def unreadable_key():
            raise OSError("invalid local runtime API key file")

        monkeypatch.setattr(serve, "llama_key", unreadable_key)
    else:
        def open_url(request, **kw):
            raise urllib.error.HTTPError(request.full_url, status, "rejected", {}, None)

        monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))

    monkeypatch.setattr(serve, "_wait_for", lambda check, *args: check())
    with pytest.raises(client.CredentialError) as error:
        serve.llama_prompt_budget(32_000)
    assert error.value.status == status


def test_cli_setup_loads_only_the_confirmed_selection(repo, monkeypatch):
    from typer.testing import CliRunner

    from brindle import cli

    monkeypatch.chdir(repo)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    touched = []
    monkeypatch.setattr(runtime, "ensure_engine", lambda *args, **kw: touched.append("engine"))
    monkeypatch.setattr(runtime, "ensure_model", lambda *args, **kw: touched.append("download"))
    monkeypatch.setattr(serve, "start_llama", lambda *args, **kw: touched.append("launch"))
    monkeypatch.setattr(serve, "wait_reachable", lambda *args, **kw: True)

    def change_then_yes(*args, **kwargs):
        set_user("local_runtime_extra", {"threads": 3})     # edited while the person was reading the question
        return True

    monkeypatch.setattr(cli.typer, "confirm", change_then_yes)
    results = []
    setup = local_setup.setup_runtime
    monkeypatch.setattr(local_setup, "setup_runtime",
                        lambda *args, **kw: results.append(setup(*args, **kw)) or results[-1])

    assert CliRunner().invoke(cli.app, ["local", "setup"]).exit_code == 1
    assert [result.code for result in results] == ["changed"] and touched == []


def test_cli_setup_is_refused_by_the_orgs_policy(repo, monkeypatch):
    from typer.testing import CliRunner

    from brindle import cli

    monkeypatch.chdir(repo)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(team_policy, "access", lambda root: team_policy.Access(error="Policy unavailable"))
    monkeypatch.setattr(local_setup, "setup_runtime", lambda *a, **kw: pytest.fail("set up despite the policy"))

    assert CliRunner().invoke(cli.app, ["local", "setup"], input="y\n").exit_code == 1


@pytest.mark.skipif(sys.platform == "win32", reason="The file-id record reader is POSIX-only")
@pytest.mark.variant("CLI setup must authorize a custom model using its registered file ID")
def test_cli_setup_accepts_a_custom_model_allowed_by_file_id(repo, monkeypatch):
    from typer.testing import CliRunner

    from brindle import cli

    monkeypatch.chdir(repo)
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(runtime, "_root", lambda: repo / "runtime")
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    weights = repo / "own.gguf"
    weights.write_bytes(b"weights")
    set_user("local_runtime_model_path", str(weights))
    file_id = runtime.register_model_file(weights)
    access = team_policy.Access(org_id="acme", allowed_providers=("brindle-local",), allowed_models=(file_id,))
    monkeypatch.setattr(team_policy, "access", lambda root: access)

    def setup(root, *, say, model, expected, authorize):
        authorize()
        return local_setup.SetupResult(ready=True, model=model)

    monkeypatch.setattr(local_setup, "setup_runtime", setup)
    assert CliRunner().invoke(cli.app, ["local", "setup"], input="y\n").exit_code == 0
