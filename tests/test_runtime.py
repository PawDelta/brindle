import hashlib
import io
import sys
import tarfile

import pytest

from brindle.native import runtime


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

    monkeypatch.setattr(runtime, "brindle_home", lambda: tmp_path)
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
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(payload))
    if unsafe:
        with pytest.raises(tarfile.FilterError):
            runtime.ensure_engine()
        assert runtime.engine_path() is None
        assert not (runtime_home / "escaped").exists()
    else:
        binary = runtime.ensure_engine()
        assert runtime.engine_path() == binary
        assert binary.read_bytes() == b"server"
        binary.write_bytes(b"broken")
        assert runtime.engine_path() is None
        assert runtime.ensure_engine().read_bytes() == b"server"


@pytest.mark.skipif(sys.platform == "win32", reason="The runtime only installs on macOS arm64")
def test_model_rejects_wrong_digest_and_recovers(runtime_home, monkeypatch):
    file = runtime.ModelFile("model.gguf", _sha(b"valid"), 5)
    spec = runtime.ModelSpec("test-model", "test/model", "pinned", (file,), 32)
    monkeypatch.setitem(runtime.MODELS, spec.name, spec)
    bodies = iter((b"wrong", b"valid"))
    monkeypatch.setattr("urllib.request.urlopen", lambda *a, **kw: Response(next(bodies)))

    with pytest.raises(RuntimeError):
        runtime.ensure_model(spec.name)
    assert not list(runtime_home.rglob("*.gguf"))
    assert runtime.ensure_model(spec.name).read_bytes() == b"valid"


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
