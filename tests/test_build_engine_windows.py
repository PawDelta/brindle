"""scripts/build_engine_windows.py's logic that needs no Windows: its pinned
downloads, the engine's layout, signing what isn't signed, and the Windows
config overlay the release job's signing setup merges into."""
import hashlib
import importlib.util
import io
import json
import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build_engine_windows", ROOT / "scripts" / "build_engine_windows.py")
bew = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = bew   # dataclasses look their module up there
spec.loader.exec_module(bew)


def test_a_download_is_kept_only_when_its_sha256_is_the_pinned_one(tmp_path):
    good = b"the real archive"
    pin = bew.Download("thing", "1.0", "https://example.invalid/thing-1.0.zip", hashlib.sha256(good).hexdigest())
    served = []

    def serving(body):
        def open_url(url):
            served.append(url)
            return io.BytesIO(body)
        return open_url

    with pytest.raises(bew.BuildError, match="not the pinned"):
        bew.fetch(pin, tmp_path, serving(b"something else"))
    assert list(tmp_path.iterdir()) == []

    file = bew.fetch(pin, tmp_path, serving(good))
    assert file == tmp_path / "thing-1.0.zip" and file.read_bytes() == good
    # Cached: not fetched again. A cached file that changed since is.
    assert bew.fetch(pin, tmp_path, serving(b"unused")) == file
    file.write_bytes(b"corrupted")
    bew.fetch(pin, tmp_path, serving(good))
    assert file.read_bytes() == good and len(served) == 3


def test_sign_config_merges_the_sign_command_into_the_engine_overlay(tmp_path, monkeypatch):
    conf = tmp_path / "tauri.windows.conf.json"
    shutil.copy(ROOT / "app/src-tauri/tauri.windows.conf.json", conf)
    before = json.loads(conf.read_text())
    command = {"cmd": "C:/kits/signtool.exe", "args": ["sign", "/fd", "SHA256", "%1"]}

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps({"cmd": "signtool.exe", "args": ["sign"]})))
    assert bew.main(["sign-config", "--conf", str(conf)]) == 1
    assert json.loads(conf.read_text()) == before

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(command)))
    assert bew.main(["sign-config", "--conf", str(conf)]) == 0
    after = json.loads(conf.read_text())
    assert after["build"] == before["build"]
    assert after["bundle"]["resources"] == before["bundle"]["resources"]
    assert bew.sign_command_in(conf) == command
    assert list(tmp_path.iterdir()) == [conf]


def test_only_unsigned_engine_files_are_signed_and_all_must_then_verify(tmp_path):
    for rel in ("python/python.exe", "python/vcruntime140.dll", "python/DLLs/_ssl.PYD", "bin/psmux.exe",
                "python/Lib/os.py", "BUILD"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    command = {"cmd": "signtool.exe", "args": ["sign", "/fd", "SHA256", "%1"]}
    signed = {tmp_path / "python/vcruntime140.dll"}
    ran = []

    def status_of(files):
        return {f: "Valid" if f in signed else "NotSigned" for f in files}

    def execute(argv):
        ran.append(argv)
        signed.update(map(Path, argv[4:]))

    assert bew.sign_engine(tmp_path, command, status_of, execute) == 3
    want = [tmp_path / "bin/psmux.exe", tmp_path / "python/DLLs/_ssl.PYD", tmp_path / "python/python.exe"]
    assert ran == [["signtool.exe", "sign", "/fd", "SHA256", *map(str, want)]]

    signed.discard(tmp_path / "bin/psmux.exe")
    with pytest.raises(bew.BuildError, match="psmux.exe"):
        bew.sign_engine(tmp_path, command, status_of, lambda argv: None)


def test_sign_commands_split_long_file_lists_and_keep_an_embedded_placeholder_per_file(monkeypatch):
    files = [Path(f"C:/engine/{name}.dll") for name in "abc"]
    monkeypatch.setattr(bew, "SIGN_BATCH_CHARS", 40)
    batches = bew.sign_argvs({"cmd": "st", "args": ["sign", "%1", "/q"]}, files)
    assert [argv[2:-1] for argv in batches] == [list(map(str, files[:2])), [str(files[2])]]
    assert all(argv[:2] == ["st", "sign"] and argv[-1] == "/q" for argv in batches)
    per_file = bew.sign_argvs({"cmd": "st", "args": ["sign", "/f:%1"]}, files)
    assert per_file == [["st", "sign", f"/f:{f}"] for f in files]


def test_pruning_keeps_a_complete_engine_and_a_gap_is_named(tmp_path):
    for rel in (*bew.PARTS, "python/Scripts/brindle.exe", "python/Lib/tkinter/__init__.py",
                "python/DLLs/_testcapi.pyd", "python/Lib/site-packages/pip/__init__.py"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_text("")
    bew.prune(tmp_path)
    assert bew.missing_parts(tmp_path) == []
    for gone in ("python/Scripts", "python/Lib/tkinter", "python/DLLs/_testcapi.pyd", "python/Lib/site-packages/pip"):
        assert not (tmp_path / gone).exists(), gone
    (tmp_path / "bin/psmux.exe").unlink()
    assert bew.missing_parts(tmp_path) == ["bin/psmux.exe"]


@pytest.mark.variant("the release workflow and the Windows config overlay are outside Python coverage")
def test_windows_release_builds_signs_and_smoke_tests_the_bundled_engine_before_publishing():
    overlay = json.loads((ROOT / "app/src-tauri/tauri.windows.conf.json").read_text())
    assert "build_engine_windows.py" in overlay["build"]["beforeBuildCommand"]
    assert overlay["bundle"]["resources"] == {"engine": "engine"}
    job = yaml.safe_load((ROOT / ".github/workflows/app-release.yml").read_text())["jobs"]["windows"]
    steps = {step.get("name"): step for step in job["steps"]}
    names = list(steps)
    signing = steps["Signing setup"]["run"]
    # Merged into the overlay, never written over it (which would drop the engine).
    assert "build_engine_windows.py sign-config" in signing and "> app/src-tauri/tauri.windows.conf.json" not in signing
    smoke = steps["Smoke test the installer"]["run"]
    for check in ("'/S'", "-m brindle --version", "psmux.exe\" -V",
                  "native_engine::tests::native_engine_installed_app_finds_its_bundled_engine"):
        assert check in smoke, check
    assert "engine" in steps["Verify signatures"]["run"]
    assert (names.index("Build (NSIS installer)") < names.index("Smoke test the installer")
            < names.index("Verify signatures") < names.index("Publish?"))
