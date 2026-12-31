"""The brindle-local and local-server entries of the available_models report
(design/org-local-models.md)."""

import io
import json
from types import SimpleNamespace
from urllib.error import URLError

import pytest

from brindle import model_availability as ma
from brindle.model_availability import reportable_models
from brindle import providers
from brindle.native import local_models, runtime

GGUF = "gguf-" + "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.mark.variant("overlapping server catalogs must deduplicate IDs without mixing them with runtime models and the own-file ID")
def test_local_report_names_brindle_models_the_own_file_and_own_server_models():
    ollama = ma.Catalog(frozenset({"qwen3-coder:30b", "bad id!"}), "ollama", authoritative=True)
    studio = ma.Catalog(frozenset({"qwen/qwen3-coder-30b", "qwen3-coder:30b"}), "compatible")
    report = ma.local_report(["qwen3.8-27b", "qwen3.5-4b"], GGUF, [ollama, studio])
    assert report == {"brindle-local": ["qwen3.5-4b", "qwen3.8-27b", GGUF],
                      "local-server": ["qwen/qwen3-coder-30b", "qwen3-coder:30b"]}
    # A server that couldn't be listed makes an empty answer inconclusive, not "none".
    assert ma.local_report([], None, [None]) is None


@pytest.mark.parametrize("error, expected", [
    pytest.param(ConnectionRefusedError, {}, marks=pytest.mark.variant(
        "a definite refusal still permits a complete empty snapshot")),
    (TimeoutError, None),
])
def test_default_server_probe_only_reports_empty_on_refusal(monkeypatch, error, expected):
    class Opener:
        def open(self, request, **kwargs):
            raise URLError(error())

    def discover(request, wait):
        payload = {"provider": request.provider, "base_url": request.base_url,
                   "api": request.api, "api_key_env": request.api_key_env, "timeout": wait}
        out = io.StringIO()
        with monkeypatch.context() as worker:
            worker.setattr(ma.sys, "stdin", SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode())))
            worker.setattr(ma.sys, "stdout", out)
            ma._worker()
        raise ma._DiscoveryError(json.loads(out.getvalue())["error"])

    monkeypatch.setattr(ma.urllib.request, "build_opener", lambda *handlers: Opener())
    monkeypatch.setattr(ma, "_isolated_discovery", discover)
    monkeypatch.setattr(providers, "which_cli", lambda name: None)
    monkeypatch.setattr(runtime, "supported", lambda: False)
    monkeypatch.setattr(local_models, "saved_servers", lambda **kwargs: [])

    assert reportable_models([]) == expected


@pytest.mark.variant("a saved hosted catalog must not enter the own-server inventory")
def test_reports_only_own_saved_servers(monkeypatch):
    monkeypatch.setattr(ma, "_isolated_discovery", lambda *args: ma.Catalog(frozenset(), "compatible"))
    monkeypatch.setattr(providers, "which_cli", lambda name: None)
    monkeypatch.setattr(runtime, "supported", lambda: False)
    monkeypatch.setattr(local_models, "saved_servers", lambda **kwargs: [
        local_models.LocalServer("own", "http://localhost:8080/v1", ("own-model",)),
        local_models.LocalServer("hosted", "https://api.openai.com/v1", ("hosted-model",)),
    ])

    assert reportable_models([]) == {"local-server": ["own-model"]}
