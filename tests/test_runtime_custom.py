import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from brindle import config, local_setup
from brindle.native import client, runner, runtime, serve


def test_setup_loads_user_files_and_rejects_a_changed_selection(repo, monkeypatch):
    weights = repo / "private weights.gguf"
    weights.write_bytes(b"weights")
    adapter = repo / "adapter.gguf"
    adapter.write_bytes(b"adapter")
    config.set_user("local_runtime_model_path", str(weights))
    config.set_user("local_runtime_lora_path", str(adapter))
    config.set_user("local_runtime_extra", {"threads": 3})
    config.set_repo(repo, "local_runtime_model_path", str(repo / "missing.gguf"))
    config.set_repo(repo, "local_runtime_extra", {"host": "0.0.0.0"})
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 12)
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 12)
    monkeypatch.setattr(config, "windows_memory", lambda: (64 * 2**30, 12 * 2**30))
    monkeypatch.setattr(runtime, "ensure_engine", lambda say: repo / "llama-server")
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr("brindle.procs.birth_of", lambda *args, **kwargs: "born")
    launched = []
    requests = []
    edit_during_probe = False

    def open_url(request, **kwargs):
        if not launched:
            raise urllib.error.URLError("connection refused")
        if request.get_method() == "POST":
            requests.append(json.loads(request.data))
            return io.BytesIO(b'{}')
        if edit_during_probe:
            config.set_user("local_runtime_extra", {"threads": 4})
        argv = launched[0]
        alias = argv[argv.index("--alias") + 1]
        return io.BytesIO(json.dumps({"data": [{"id": alias}]}).encode())

    def start(argv, **kwargs):
        launched.append(argv)
        return SimpleNamespace(pid=4242, poll=lambda: None)

    def unexpected_download(*args):
        pytest.fail("custom model setup must skip the managed model download")

    monkeypatch.setattr(runtime, "ensure_model", unexpected_download)
    monkeypatch.setattr(client, "_opener", lambda **kwargs: SimpleNamespace(open=open_url))
    monkeypatch.setattr(serve.spawn, "start", start)
    assert local_setup.setup_runtime(repo, say=lambda line: None)
    argv, = launched
    assert argv[argv.index("--model") + 1] == str(weights.resolve())
    assert argv[argv.index("--lora") + 1] == str(adapter.resolve())
    assert argv[argv.index("--threads") + 1] == "3"
    assert argv[argv.index("--host") + 1] == "127.0.0.1"
    endpoint = client.Endpoint(serve.llama_base_url(runtime.CUSTOM_MODEL), runtime.CUSTOM_MODEL)
    api = client.Client(endpoint)
    api._post({"model": endpoint.model})
    assert requests[0]["model"] == argv[argv.index("--alias") + 1]
    assert local_setup.setup_runtime(repo)

    edit_during_probe = True
    with pytest.raises(client.ClientError):
        api._post({"model": endpoint.model})
    edit_during_probe = False
    assert not local_setup.setup_runtime(repo)
    config.set_user("local_runtime_extra", {"threads": 3})
    adapter.write_bytes(b"replacement adapter")
    assert not local_setup.setup_runtime(repo)
    with pytest.raises(client.ClientError):
        api._post({"model": endpoint.model})
    assert len(launched) == len(requests) == 1


def test_runtime_refuses_extra_security_flags(repo, monkeypatch):
    config.set_user("local_runtime_extra", {"api-key-file": "elsewhere"})
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(serve.spawn, "start", lambda *args, **kwargs: pytest.fail("launched with a refused flag"))
    server = serve.Server(serve.llama_base_url().removesuffix("/v1"), models=[runtime.PREFERRED_MODEL])
    with pytest.raises(ValueError, match="unsupported"):
        serve.start_llama(server, context_tokens=4096, parallel=1, repo_root=None)


def test_memory_check_counts_the_adapter_and_refuses_unknown_size(repo, monkeypatch):
    weights = repo / "weights.gguf"
    adapter = repo / "adapter.gguf"
    weights.write_bytes(b"weights")
    adapter.write_bytes(b"adapter")
    config.set_user("local_runtime_model_path", str(weights))
    config.set_user("local_runtime_lora_path", str(adapter))
    config.set_repo(repo, "local_runtime_lora_path", str(adapter))
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "0")
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: 10 / 2**30)
    monkeypatch.setattr(config, "windows_memory", lambda: (64 * 2**30, 10))
    monkeypatch.setattr(local_setup, "file_cache_gb", lambda: 0)
    monkeypatch.setattr(serve, "llama_model_resident", lambda *args: False)
    base = serve.llama_base_url(runtime.CUSTOM_MODEL)
    assert local_setup.endpoint_memory_problem(base, runtime.CUSTOM_MODEL)
    config.set_user("local_runtime_lora_path", None)
    assert local_setup.endpoint_memory_problem(base, runtime.CUSTOM_MODEL) is None
    weights.unlink()
    assert local_setup.endpoint_memory_problem(base, runtime.CUSTOM_MODEL)


def test_setup_stops_if_the_selection_changes_during_engine_install(repo, monkeypatch):
    weights = repo / "weights.gguf"
    weights.write_bytes(b"weights")
    config.set_user("local_runtime_model_path", str(weights))
    monkeypatch.setattr(runtime, "supported", lambda: True)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 64)
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(runtime, "engine_path", lambda: repo / "llama-server")
    monkeypatch.setattr(runtime, "ensure_model", lambda *args: weights)
    monkeypatch.setattr(runtime, "model_path", lambda model: weights)

    def install_engine(say):
        config.set_user("local_runtime_extra", {"threads": 4})
        return repo / "llama-server"

    def unexpected_launch(*args, **kwargs):
        pytest.fail("setup must not launch a configuration that changed during installation")

    monkeypatch.setattr(runtime, "ensure_engine", install_engine)
    monkeypatch.setattr(serve.spawn, "start", unexpected_launch)
    assert not local_setup.setup_runtime(repo)
    assert not serve.started_servers()
