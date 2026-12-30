import hashlib
import io
import os
import sys
import tarfile

import pytest

from brindle import filelock, procs
from brindle.native import manage, runtime, serve

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="The managed runtime installs on macOS")


@pytest.fixture
def downloads(monkeypatch, tmp_path):
    home = tmp_path / "home"
    monkeypatch.setenv("BRINDLE_HOME", str(home))
    monkeypatch.setattr("brindle.config.user_settings", lambda: {})
    payload = b"pinned model"
    shard = runtime.ModelFile("model.gguf", hashlib.sha256(payload).hexdigest(), len(payload))
    spec = runtime.ModelSpec("test-model", "test/model", "revision", (shard,), 1)
    monkeypatch.setattr(runtime, "MODELS", {spec.name: spec})
    path = runtime._model_dir(spec) / shard.name
    path.parent.mkdir(parents=True)
    path.write_bytes(payload)
    return path


def test_status_and_remove_downloads(downloads, monkeypatch):
    root = runtime._root()
    archive = root / runtime._ENGINE_ARCHIVE
    binary = root / runtime._ENGINE_RELEASE / "bin" / "llama-server"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(b"binary")
    binary.chmod(0o755)
    with tarfile.open(archive, "w:gz") as bundle:
        engine = tarfile.TarInfo("bin/llama-server")
        engine.size = binary.stat().st_size
        bundle.addfile(engine, io.BytesIO(binary.read_bytes()))
    monkeypatch.setattr(runtime, "_ENGINE_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest())
    shard = runtime.MODELS["test-model"].files[0]
    partial = downloads.with_name(f"{downloads.name}.{shard.sha256}.part")
    partial.write_bytes(b"unfinished")
    own = binary.with_name("own.gguf")
    own.write_bytes(b"own model")
    lora = downloads.with_name(f".{downloads.name}.verified")
    lora.write_bytes(b"own adapter")
    monkeypatch.setattr("brindle.config.user_settings", lambda: {"local_runtime_lora_path": str(lora)})

    assert manage.status(lambda _: None)
    with manage._root() as directory:
        assert directory is not None
        files, engine_installed, models = manage._inventory(directory, manage._model_dirs())
    assert engine_installed and models == {"test-model": True}
    assert set(files) == {path.relative_to(root) for path in (archive, binary, downloads, partial, lora)}
    assert not manage.remove(lambda _: None, lambda _: False)
    assert downloads.exists() and binary.exists()
    assert manage.remove(lambda _: None, lambda _: True)
    assert all(not path.exists() for path in (archive, binary, downloads, partial))
    assert own.exists() and lora.exists()
    assert manage.remove(lambda _: None, lambda _: pytest.fail("No downloads remain"))


def test_remove_refuses_owned_server_and_download_lock(downloads, monkeypatch):
    host = serve.llama_base_url().removesuffix("/v1")
    serve._save_started({host: (os.getpid(), "started")})
    monkeypatch.setattr(procs, "birth_of", lambda pid, steady: "started")

    def unexpected_confirmation(_):
        pytest.fail("The runtime is in use")

    assert not manage.remove(lambda _: None, unexpected_confirmation)
    # Same PID, different process birth. Only the download lock now blocks removal.
    monkeypatch.setattr(procs, "birth_of", lambda pid, steady: "replacement")
    with filelock.locked(downloads.parent / ".install.lock"):
        assert not manage.remove(lambda _: None, unexpected_confirmation)
    assert downloads.exists()
    assert manage.remove(lambda _: None, lambda _: True)
    assert not downloads.exists()


def test_remove_refuses_model_directory_link(downloads, tmp_path):
    folder = downloads.parent
    outside = tmp_path / "outside"
    folder.rename(outside)
    folder.symlink_to(outside, target_is_directory=True)
    assert not manage.remove(lambda _: None, lambda _: pytest.fail("Linked runtime folder"))
    assert (outside / downloads.name).exists()
    assert not (outside / ".install.lock").exists()


@pytest.mark.variant("a file replaced while the person decides must not be deleted")
def test_remove_rechecks_after_confirmation(downloads):
    def confirm(_):
        downloads.write_bytes(b"replacement download")
        return True

    assert not manage.remove(lambda _: None, confirm)
    assert downloads.read_bytes() == b"replacement download"


@pytest.mark.variant("a server started while the person decides must block removal")
def test_remove_refuses_server_started_during_confirmation(downloads, monkeypatch):
    host = serve.llama_base_url().removesuffix("/v1")
    monkeypatch.setattr(procs, "birth_of", lambda pid, steady: "started")

    def confirm(_):
        serve.record_started(host, os.getpid())
        return True

    assert not manage.remove(lambda _: None, confirm)
    assert downloads.exists()


def test_remove_refuses_server_with_unavailable_birth_after_sweep(downloads, monkeypatch):
    host = serve.llama_base_url().removesuffix("/v1")
    serve._save_started({host: (os.getpid(), None)})
    monkeypatch.setattr(serve, "hosts_in_use", lambda db: set())
    assert serve.stop_unused(None) == []
    assert not manage.remove(lambda _: None, lambda _: pytest.fail("Server is still running"))
    assert downloads.exists()


def test_remove_preserves_unconfigured_model_at_pinned_path(downloads):
    downloads.write_bytes(b"custom model")  # same size as the download
    assert manage.remove(lambda _: None, lambda _: pytest.fail("Only user weights are present"))
    assert downloads.read_bytes() == b"custom model"


@pytest.mark.variant("a replaced engine archive member must not be counted or removed beside a verified member")
def test_remove_all_skips_replaced_engine_member(downloads, monkeypatch):
    root = runtime._root()
    archive = root / runtime._ENGINE_ARCHIVE
    folder = root / runtime._ENGINE_RELEASE / "bin"
    folder.mkdir(parents=True)
    verified = folder / "llama-server"
    replaced = folder / "helper"
    target = folder / "helper-target"
    alias = folder / "helper-link"
    alias_chain = folder / "helper-link-chain"
    verified.write_bytes(b"server")
    verified.chmod(0o755)
    replaced.write_bytes(b"pinned")
    target.write_bytes(b"target")
    alias.symlink_to("helper-target")
    alias_chain.symlink_to("helper-link")
    with tarfile.open(archive, "w:gz") as bundle:
        for name, path in (("bin/llama-server", verified), ("bin/helper", replaced),
                           ("bin/helper-target", target)):
            member = tarfile.TarInfo(name)
            member.size = path.stat().st_size
            with path.open("rb") as source:
                bundle.addfile(member, source)
        chain_link = tarfile.TarInfo("bin/helper-link-chain")     # before its target: order must not matter
        chain_link.type = tarfile.SYMTYPE
        chain_link.linkname = "helper-link"
        bundle.addfile(chain_link)
        link = tarfile.TarInfo("bin/helper-link")
        link.type = tarfile.SYMTYPE
        link.linkname = "helper-target"
        bundle.addfile(link)
    monkeypatch.setattr(runtime, "_ENGINE_SHA256", hashlib.sha256(archive.read_bytes()).hexdigest())
    replaced.write_bytes(b"custom")
    target.write_bytes(b"custom")

    plan = manage.plan_removal()
    relative = replaced.relative_to(root)
    assert relative not in plan.files
    assert alias.relative_to(root) not in plan.files
    assert alias_chain.relative_to(root) not in plan.files
    assert target.relative_to(root) not in plan.files
    manage.apply_removal(plan)
    assert not verified.exists()
    assert replaced.read_bytes() == b"custom"
    assert target.read_bytes() == b"custom"
    assert alias.is_symlink()
    assert alias_chain.is_symlink()
