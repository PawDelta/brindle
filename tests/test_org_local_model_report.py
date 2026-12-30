"""The brindle-local and local-server entries of the available_models report
(design/org-local-models.md). The engine side is stubbed: strict xfail until built."""
import pytest

from brindle import model_availability as ma

GGUF = "gguf-" + "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


@pytest.mark.xfail(raises=NotImplementedError, strict=True, reason="stub: design/org-local-models.md")
def test_local_report_names_brindle_models_the_own_file_and_own_server_models():
    ollama = ma.Catalog(frozenset({"qwen3-coder:30b", "bad id!"}), "ollama", authoritative=True)
    studio = ma.Catalog(frozenset({"qwen/qwen3-coder-30b", "qwen3-coder:30b"}), "compatible")
    report = ma.local_report(["qwen3.8-27b", "qwen3.5-4b"], GGUF, [ollama, studio])
    assert report == {"brindle-local": ["qwen3.5-4b", "qwen3.8-27b", GGUF],
                      "local-server": ["qwen/qwen3-coder-30b", "qwen3-coder:30b"]}
    # A server that couldn't be listed makes an empty answer inconclusive, not "none".
    assert ma.local_report([], None, [None]) is None
