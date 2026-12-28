import io
import os
import urllib.error
from pathlib import Path
from types import SimpleNamespace

import pytest

from brindle import local_setup
from brindle.config import RepoConfig
from brindle.native import client, runner, runtime, serve
from brindle.native.client import Client
from brindle.profiles import Profile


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
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (16 * 2**30, 12 * 2**30))
    monkeypatch.setattr("brindle.procs.birth_of", lambda pid, **kw: "born")
    launched = []
    online = True

    def start(argv, **kw):
        launched.append(argv)
        return SimpleNamespace(pid=4242)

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
    serve.ensure(None, RepoConfig(), parallel=2)
    serve.ensure(None, RepoConfig(), parallel=2)
    argv, = launched
    assert argv[argv.index("--ctx-size") + 1] == "16384"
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
    live = {host}
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: live)
    stopped = []
    monkeypatch.setattr(serve, "_stop_group", lambda pid, birth, grace: stopped.append(pid) or True)
    assert serve.stop_unused(db) == []
    live.clear()
    serve.stop_unused(db)
    assert stopped == [4242]
    assert serve.started_servers() == {}


@pytest.mark.parametrize(("known_model", "free", "refused"), [
    (True, 6, False),
    (True, 5, True),
    (False, 6, True),
    (True, float("nan"), True),
])
def test_llama_admission_checks_model_size_and_available_memory(monkeypatch, known_model, free, refused):
    monkeypatch.setenv("BRINDLE_LOCAL_MEMORY_MARGIN_GB", "4")
    monkeypatch.setattr(local_setup, "free_memory_gb", lambda: free)
    monkeypatch.setattr(local_setup.config, "windows_memory", lambda: (16 * 2**30, free * 2**30))
    model = runtime.ModelSpec("tiny", "repo", "rev", (
        runtime.ModelFile("first.gguf", "sha", 2**30),
        runtime.ModelFile("second.gguf", "sha", 2**30),
    ), 0)
    monkeypatch.setattr(runtime, "MODELS", {"tiny": model} if known_model else {})
    problem = local_setup.endpoint_memory_problem(serve.llama_base_url(), "tiny", ollama=False)
    assert bool(problem) is refused


def test_llama_http_error_redacts_the_key(monkeypatch):
    key = "a" * 64
    monkeypatch.setattr(serve, "llama_key", lambda: key)

    def reject(request, **kw):
        body = io.BytesIO(request.get_header("Authorization").encode())
        raise urllib.error.HTTPError(request.full_url, 400, "bad request", {}, body)

    monkeypatch.setattr(client, "_opener", lambda **kw: SimpleNamespace(open=reject))
    endpoint = client.Endpoint(serve.llama_base_url(), "tiny")
    with pytest.raises(client.ClientError) as error:
        Client(endpoint)._post({})
    assert error.value.status == 400
    assert key not in str(error.value) and key not in error.value.body
