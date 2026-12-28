import io
import urllib.error
from types import SimpleNamespace

from brindle import local_setup, picker, profiles, worker_models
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
        if not swept:
            swept.append(serve.stop_unused(db))
        return io.BytesIO(models)

    def download_engine(say):
        if not failed:
            failed.append(True)
            raise OSError("download failed")
        return repo / "llama-server"

    def download_weights(model, say):
        weights.append(model)
        set_repo(repo, "local_runtime_context_tokens", 4096)
        set_user("routing_light", "claude-haiku")
        return repo / "weights.gguf"

    monkeypatch.setattr(runtime, "ensure_engine", download_engine)
    monkeypatch.setattr(runtime, "ensure_model", download_weights)
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "model_path", lambda model: repo / "weights.gguf")
    monkeypatch.setattr(serve.spawn, "start", start)
    monkeypatch.setattr(serve, "_is_llama_server", lambda pid: True)
    monkeypatch.setattr(serve, "_stop_group", lambda *args: True)
    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    assert not any(serve.is_llama(s.host) for s in serve.local_servers(root))
    picks = worker_models.offered(acc, "light", root)
    ordered = [m.id for how in worker_models.HOW for m in picks if m.how == how]
    choice = str(ordered.index(runtime.PICK_ID) + 1)
    output = []
    failed = []

    def pick():
        keys = iter(("1", choice, "q"))
        picker.workers_screen(acc, key=lambda: next(keys), is_ready=lambda m: False, echo=output.append)

    pick()
    assert not launched and not user_settings().get("routing_light")
    assert any(line.startswith("✗") for line in output)
    pick()
    assert user_settings()["routing_light"] == "claude-haiku"
    assert swept == [[]] and serve.started_servers()
    pick()
    assert weights == [runtime.PREFERRED_MODEL]
    assert user_settings()["routing_light"] == runtime.PICK_ID
    assert load_repo_config(root).routing["light"] == [runtime.DEVELOPER_PROFILE]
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


def test_runtime_rejects_insufficient_memory_before_download(repo, monkeypatch):
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 16)

    def unexpected_download(say):
        raise AssertionError("a model cannot fit")

    monkeypatch.setattr(runtime, "ensure_engine", unexpected_download)
    result = local_setup.setup_runtime(repo)
    assert not result and result.fallback and result.reason


def test_runner_caps_prompt_budget_at_the_live_slot_size(db, repo, monkeypatch):
    root = str(repo)
    set_repo(repo, "local_runtime_context_tokens", 64_000)
    db.add_workspace(Workspace("ws", root, "feature", "worktree", "feature", None, root, None, "", 0))
    db.add_agent(Agent("worker", "ws", runtime.DEVELOPER_PROFILE, "native", None, "assign", "idle", "", None, 0))
    monkeypatch.setattr("brindle.agents._profile_for", lambda *args: profiles.load_profile(runtime.DEVELOPER_PROFILE))
    monkeypatch.setattr("brindle.agents._check_launch_model", lambda *args: None)

    def open_url(request, **kw):
        assert request.full_url == serve.llama_base_url().removesuffix("/v1") + "/props"
        return io.BytesIO(b'{"default_generation_settings": {"n_ctx": 40192}}')

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=open_url))
    loops = []

    class RecordLoop(runner.NativeAgent):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            loops.append(self)

    monkeypatch.setattr(runner, "NativeAgent", RecordLoop)
    assert runner.run_native(db, "worker", exit_when_idle=True) == 0
    loop, = loops
    assert loop.config.context_tokens == 32_000
