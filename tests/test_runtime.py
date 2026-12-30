import hashlib
import io
import itertools
import os
import sys
import tarfile

import pytest

from brindle import local_setup, picker, profiles, worker_models
from brindle.config import load_repo_config
from brindle.native import runner, runtime, serve
from brindle.pro import team_policy


def _sha(data):
    return hashlib.sha256(data).hexdigest()


class Response(io.BytesIO):
    def __init__(self, data, status=200, headers=None):
        super().__init__(data)
        self.status = status
        self.headers = headers or {}


@pytest.fixture
def runtime_home(monkeypatch, tmp_path):
    def unexpected_network(*args, **kwargs):
        pytest.fail("Unexpected runtime download")

    monkeypatch.setenv("BRINDLE_HOME", str(tmp_path))
    monkeypatch.setattr("platform.system", lambda: "Darwin")
    monkeypatch.setattr("platform.machine", lambda: "arm64")
    monkeypatch.setattr("urllib.request.urlopen", unexpected_network)
    return tmp_path / "runtime"


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
@pytest.mark.parametrize("honors_range", [
    True,
    pytest.param(False, marks=pytest.mark.variant("A full response must replace the partial bytes")),
])
def test_model_resumes_and_requires_every_shard(runtime_home, monkeypatch, honors_range):
    name = "test-model"
    files = tuple(
        runtime.ModelFile(filename, _sha(data), len(data))
        for filename, data in (("first.gguf", b"first"), ("second.gguf", b"second"))
    )
    spec = runtime.ModelSpec(name, "test/model", "pinned", files, 32)
    monkeypatch.setitem(runtime.MODELS, name, spec)

    def responses(request, **kwargs):
        if request.full_url.endswith("first.gguf"):
            return Response(b"first")
        if request.get_header("Range") is None:
            return Response(b"sec")
        if honors_range:
            return Response(b"ond", 206, {"Content-Range": "bytes 3-5/6"})
        return Response(b"second")

    monkeypatch.setattr("urllib.request.urlopen", responses)
    with pytest.raises(RuntimeError):
        runtime.ensure_model(name)
    assert runtime.model_path(name) is None
    model = runtime.ensure_model(name)
    assert model.read_bytes() == b"first"
    second = model.with_name("second.gguf")
    assert second.read_bytes() == b"second"
    assert runtime.model_path(name) == model
    second.write_bytes(b"broken")
    assert runtime.model_path(name) is None


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
@pytest.mark.parametrize("unsafe", [
    None,
    "path",
    pytest.param("link", marks=pytest.mark.variant("A safe member name can still have an escaping link target")),
])
def test_engine_install(runtime_home, monkeypatch, unsafe):
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        binary = tarfile.TarInfo("build/llama-server")
        binary.mode = 0o755
        binary.size = 6
        archive.addfile(binary, io.BytesIO(b"server"))
        if unsafe == "path":
            archive.addfile(tarfile.TarInfo("../escaped"))
        if unsafe == "link":
            link = tarfile.TarInfo("escape")
            link.type = tarfile.SYMTYPE
            link.linkname = "../escaped"
            archive.addfile(link)
    payload = data.getvalue()
    monkeypatch.setattr(runtime, "_ENGINE_SHA256", _sha(payload))
    monkeypatch.setattr("urllib.request.urlopen",
                        lambda *a, **kw: Response(payload, headers={"Content-Length": str(len(payload))}))
    if unsafe:
        with pytest.raises(tarfile.FilterError):
            runtime.ensure_engine()
        assert runtime.engine_path() is None
        assert not (runtime_home / "escaped").exists()
    else:
        binary = runtime.ensure_engine()
        assert binary.read_bytes() == b"server"
        with monkeypatch.context() as cached:
            cached.setattr(hashlib, "file_digest", lambda *args: pytest.fail("Rehashed engine"))
            assert runtime.engine_path() == binary
        binary.write_bytes(b"broken")
        assert runtime.engine_path() is None
        assert runtime.ensure_engine().read_bytes() == b"server"


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
@pytest.mark.variant("a wrong-digest file must be refused and removed, never left to be loaded")
def test_model_rejects_wrong_digest_and_recovers(runtime_home, monkeypatch):
    file = runtime.ModelFile("model.gguf", _sha(b"valid"), 5)
    spec = runtime.ModelSpec("test-model", "test/model", "pinned", (file,), 32)
    monkeypatch.setitem(runtime.MODELS, spec.name, spec)
    bodies = iter((b"wrong", b"valid"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(next(bodies)))

    def refused():
        raise LookupError("no longer allowed")

    with pytest.raises(LookupError):
        runtime.ensure_model(spec.name, check=refused)     # nothing is fetched: both bodies are left
    with pytest.raises(RuntimeError):
        runtime.ensure_model(spec.name)
    assert not list(runtime_home.rglob("*.gguf"))
    assert runtime.ensure_model(spec.name).read_bytes() == b"valid"


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_airgap_blocks_missing_model_but_keeps_verified_cache(runtime_home, monkeypatch):
    item = runtime.ModelFile("model.gguf", _sha(b"valid"), 5)
    spec = runtime.ModelSpec("test-model", "test/model", "pinned", (item,), 32)
    monkeypatch.setitem(runtime.MODELS, spec.name, spec)
    monkeypatch.setenv("BRINDLE_AIRGAP", "1")
    calls = []
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: calls.append(a))

    result = local_setup.download_model(spec.name)
    assert not result and "air-gap" in result.reason
    assert not calls
    path = runtime._model_dir(spec) / item.name
    path.write_bytes(b"valid")
    assert runtime.ensure_model(spec.name) == path
    assert not calls


def test_unsupported_platform_skips_install(runtime_home, monkeypatch):
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    with pytest.raises(RuntimeError):
        runtime.ensure_engine()
    with pytest.raises(RuntimeError):
        runtime.ensure_model("qwen3.8-27b")
    assert not runtime_home.exists()


def test_engine_requires_safe_tar_extraction(runtime_home, monkeypatch):
    monkeypatch.delattr(tarfile, "data_filter", raising=False)
    with pytest.raises(RuntimeError):
        runtime.ensure_engine()
    assert not runtime_home.exists()


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_unchanged_files(runtime_home, monkeypatch):
    item = runtime.ModelFile("model.gguf", _sha(b"valid"), 5)
    spec = runtime.ModelSpec("test-model", "test/model", "pinned", (item,), 16)
    monkeypatch.setitem(runtime.MODELS, spec.name, spec)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(b"valid"))
    path = runtime.ensure_model(spec.name)
    with monkeypatch.context() as cached:
        cached.setattr(hashlib, "file_digest", lambda *args: pytest.fail("Rehashed weights"))
        assert runtime.model_path(spec.name) == path
    path.with_name(f".{path.name}.verified").write_text("{broken")
    assert runtime.model_path(spec.name) == path
    original = path.stat()
    replacement = path.with_suffix(".replacement")
    replacement.write_bytes(b"wrong")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(path)
    assert runtime.model_path(spec.name) is None


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_progress(runtime_home, monkeypatch):
    messages = []
    body = b"x" * 100
    clock = itertools.count()
    monkeypatch.setattr(runtime.time, "monotonic", lambda: next(clock) / 10)
    monkeypatch.setattr(runtime, "_CHUNK_SIZE", 1)
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(body))
    runtime_home.mkdir()
    events = []
    runtime._download("https://example.com/file", runtime_home / "model", _sha(body), messages.append, len(body),
                      events.append)
    assert 2 < len(messages) < 10      # said now and then, not per chunk
    *moving, checking, installing = events
    received = [event.received for event in moving]
    assert received == sorted(received) and (received[0], received[-1]) == (0, 100) and 10 < len(received) < 50
    assert {(event.phase, event.file, event.total) for event in moving} == {("download", "model", 100)}
    assert (checking, installing) == (runtime.Progress("verify", "model"), runtime.Progress("install", "model"))


@pytest.mark.variant("A 16 GiB Mac must confirm the smaller download and save routing for the installed 4B model")
def test_small_mac(runtime_home, repo, monkeypatch):
    monkeypatch.chdir(repo)
    monkeypatch.setattr(local_setup, "machine_memory_gb", lambda: 16)
    monkeypatch.setattr(local_setup, "endpoint_memory_problem", lambda *args, **kwargs: None)
    monkeypatch.setattr(runner, "llama_status", lambda *args: (False, None))
    monkeypatch.setattr(runtime, "ensure_engine", lambda say: repo / "llama-server")
    installed = []
    monkeypatch.setattr(runtime, "ensure_model", lambda model, say, **kw: installed.append(model))
    monkeypatch.setattr(serve, "start_llama", lambda server, **kw: None)
    monkeypatch.setattr(serve, "wait_reachable", lambda *args, **kw: True)
    monkeypatch.setattr(serve, "reachable", lambda server, **kw: server.models == installed)
    acc = team_policy.Access()
    monkeypatch.setattr(team_policy, "access", lambda root: acc)
    picks = worker_models.offered(acc, "light", str(repo))
    ordered = [m for how in worker_models.HOW for m in picks if m.how == how]
    choice = next(str(i) for i, m in enumerate(ordered, 1) if m.how == worker_models.RUNTIME)
    keys = iter(("1", choice, "q"))
    prompts = []
    picker.workers_screen(acc, key=lambda: next(keys), is_ready=lambda m: False, echo=lambda _: None,
                          runtime_confirm=lambda prompt: prompts.append(prompt) or True)
    name, = load_repo_config(str(repo)).routing["light"]
    assert installed == ["qwen3.5-4b"]
    assert profiles.load_profile(name, str(repo)).model == "qwen3.5-4b"
    assert "3 GB" in prompts[0]
    server, = [s for s in serve.local_servers(str(repo)) if serve.is_llama(s.host)]
    assert server.models == ["qwen3.5-4b"]


@pytest.mark.variant("Regression: an invalid config file must not break listing profiles")
def test_profiles_still_list_when_the_config_is_broken(repo, monkeypatch):
    from brindle import profiles

    monkeypatch.setattr(runtime, "supported", lambda: True)
    (repo / ".brindle").mkdir(exist_ok=True)
    (repo / ".brindle" / "config.json").write_text("{", encoding="utf-8")

    assert "developer" in profiles.profile_names(str(repo))


@pytest.mark.variant("Regression: Ollama being off skipped every other local server and sent work to a hosted model")
def test_routing_checks_only_the_picked_local_server(repo, monkeypatch):
    from dataclasses import replace

    from brindle import agents, autopilot, provider_health

    picked = replace(profiles.load_profile("dev.qwen3-coder", str(repo)), base_url="http://127.0.0.1:1234/v1")
    monkeypatch.setattr(agents, "model_problem", lambda *args, **kw: None)
    monkeypatch.setattr(provider_health, "check",
                        lambda *args, **kw: provider_health.Health(provider_health.OK))
    cfg = load_repo_config(str(repo))
    up = {"http://127.0.0.1:1234"}      # Ollama, which the built-in profiles name, is off
    monkeypatch.setattr(serve, "reachable", lambda server, *args, **kw: server.host in up)
    assert autopilot._unavailable(picked.name, cfg, str(repo), profile=picked) is None
    up = {"http://127.0.0.1:11434"}
    assert autopilot._unavailable(picked.name, cfg, str(repo), profile=picked)
    # A hosted pick's key may be only in the keystore: nothing local to be down.
    monkeypatch.delenv("BRINDLE_TEST_KEY", raising=False)
    hosted = replace(picked, base_url="https://example.invalid/v1", api_key_env="BRINDLE_TEST_KEY")
    assert autopilot._unavailable(hosted.name, cfg, str(repo), profile=hosted) is None


def test_a_new_session_offers_the_runtime_without_ollama(repo, monkeypatch):
    from brindle.native import leads

    monkeypatch.setattr(serve, "ollama_available", lambda: False)
    asked = []
    monkeypatch.setattr(serve, "reachable", lambda server, **kw: asked.append((server.host, kw)) or True)
    llama = profiles.load_profile(runtime.DEVELOPER_PROFILE, str(repo))
    assert leads._runs(llama, str(repo), local_has=lambda *args: False, cloud_ready=lambda api: False)
    (_, how), = asked
    assert how["require_model"]
