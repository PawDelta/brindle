"""scripts/build_engine_windows.py's logic that needs no Windows: its pinned
downloads, the engine's layout, signing what isn't signed, and the Windows
config overlay the release job's signing setup merges into."""
import hashlib
import importlib.util
import io
import json
import shutil
import sys
import tarfile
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


def test_update_while_running_each_build_lands_in_its_own_folder_and_only_the_pointer_is_shared(tmp_path):
    """What the installer writes for two builds: an update to B writes no path
    of A's (the running daemon's and psmux's files) but the pointer."""
    out = tmp_path / "engine"

    def staged(name):
        stage = tmp_path / name
        for rel in bew.PARTS:
            (stage / rel).parent.mkdir(parents=True, exist_ok=True)
            (stage / rel).write_text(name)
        return stage

    def installed():
        return {p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()}

    (out / "python").mkdir(parents=True)   # the flat engine of a build from before
    (out / "python" / "python.exe").write_text("flat")
    a = bew.place_build(staged("a"), out, "aaaa")
    assert bew.built_engine(out) == a == out / "aaaa" and bew.missing_parts(a) == []
    files_a = installed()
    b = bew.place_build(staged("b"), out, "bbbb")
    assert bew.built_engine(out) == b and (b / "BUILD").read_text() == "b"
    files_b = installed()
    # The bundle carries the new build alone, and the two share the pointer only.
    assert sorted(p.name for p in out.iterdir()) == ["BUILD", "bbbb"]
    assert files_a & files_b == {"BUILD"}
    assert all(f.startswith("bbbb/") for f in files_b - {"BUILD"})
    with pytest.raises(bew.BuildError):
        bew.place_build(staged("c"), out, "../c")


def _crate(name, version, license=None, files=None, authors=()):
    """A published .crate (a gzipped tar) as crates.io serves one, and its url, lock entry and sha256."""
    manifest = ["[package]", f'name = "{name}"', f'version = "{version}"', f"authors = {json.dumps(list(authors))}"]
    if license:
        manifest.append(f"license = {json.dumps(license)}")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for rel, text in {"Cargo.toml": "\n".join(manifest), "src/lib.rs": "", **(files or {})}.items():
            data = text.encode()
            info = tarfile.TarInfo(f"{name}-{version}/{rel}")
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    body = buf.getvalue()
    digest = hashlib.sha256(body).hexdigest()
    lock = (f'[[package]]\nname = "{name}"\nversion = "{version}"\n'
            f'source = "{bew.CRATES_REGISTRY}"\nchecksum = "{digest}"\n')
    return bew.CRATE_URL.format(name=name, version=version), body, lock


def _serving(pages):
    def open_url(url):
        return io.BytesIO(pages[url])
    return open_url


def test_crate_licence_files_of_each_locked_crate_are_fetched_checked_and_written(tmp_path, monkeypatch):
    a_url, a_body, a_lock = _crate("alpha", "1.2.3", "MIT OR Apache-2.0",
                                   {"LICENSE-MIT": "alpha MIT text", "LICENSE-APACHE": "Apache text", "README.md": "x"})
    b_url, b_body, b_lock = _crate("beta", "0.4.0", "Zlib", {"license.txt": "beta zlib text"})
    own = '[[package]]\nname = "psmux"\nversion = "3.4.0"\n'   # the workspace's own: no source, not fetched
    lock = "version = 3\n\n" + "\n".join([own, a_lock, b_lock])
    pages = {a_url: a_body, b_url: b_body}

    dest = tmp_path / "licenses"
    assert bew.write_crate_licenses(lock, dest, tmp_path / "cache", _serving(pages)) == 3
    assert {p.name: p.read_text() for p in dest.iterdir()} == {
        "rust-alpha-1.2.3-LICENSE-MIT.txt": "alpha MIT text\n",
        "rust-alpha-1.2.3-LICENSE-APACHE.txt": "Apache text\n",
        "rust-beta-0.4.0-license.txt": "beta zlib text\n",
    }

    # A crate that isn't the one the lock's checksum names is refused, and writes nothing.
    pages[b_url] = _crate("beta", "0.4.0", "Zlib", {"license.txt": "swapped"})[1]
    again = tmp_path / "again"
    with pytest.raises(bew.BuildError, match="beta-0.4.0.crate: its sha256 is"):
        bew.write_crate_licenses(lock, again, tmp_path / "cache2", _serving(pages))
    assert not again.exists()

    # The same for psmux's own pinned lock and vendored forks, which land beside them.
    lock_url = "https://example.invalid/Cargo.lock"
    vendored_url = "https://example.invalid/vt100-psmux/LICENSE"
    monkeypatch.setattr(bew, "PSMUX_LOCK", bew.Download("lock", "1", lock_url, hashlib.sha256(lock.encode()).hexdigest()))
    monkeypatch.setattr(bew, "PSMUX_VENDORED", (
        bew.Download("vt100-psmux", "3.4.0", vendored_url, hashlib.sha256(b"Jesse Luehrs MIT").hexdigest()),))
    pages = {a_url: a_body, b_url: b_body, lock_url: lock.encode(), vendored_url: b"Jesse Luehrs MIT"}
    out = tmp_path / "engine-licenses"
    assert bew.add_psmux_crate_licenses(out, tmp_path / "dl", _serving(pages)) == 4
    assert (out / "rust-vt100-psmux-3.4.0-LICENSE.txt").read_text() == "Jesse Luehrs MIT"
    assert (out / "rust-alpha-1.2.3-LICENSE-MIT.txt").is_file()


def test_crate_licence_standard_text_names_the_crate_and_authors_when_it_ships_no_file(tmp_path):
    mit_url, mit_body, mit_lock = _crate("vtp", "0.6.2", "MIT/Apache-2.0", authors=["Wez Furlong <wez@example.invalid>"])
    # Not the first license that has a text: Zlib comes before an Apache exception, and one OR side is enough.
    exc_url, exc_body, exc_lock = _crate("exc", "1.0.0", "Apache-2.0 WITH LLVM-exception OR Zlib")
    asis_url, asis_body, asis_lock = _crate("asis", "2.0.0", "BSL-1.0", {"LICENSE_1_0.txt": "Boost text"})
    lock = "\n".join([mit_lock, exc_lock, asis_lock])
    pages = {mit_url: mit_body, exc_url: exc_body, asis_url: asis_body}

    dest = tmp_path / "licenses"
    assert bew.write_crate_licenses(lock, dest, tmp_path / "cache", _serving(pages)) == 3
    mit = (dest / "rust-vtp-0.6.2-standard-MIT.txt").read_text()
    assert "vtp 0.6.2" in mit and "MIT/Apache-2.0" in mit
    assert "Copyright (c) Wez Furlong <wez@example.invalid>" in mit and "Permission is hereby granted" in mit
    assert bew.COPYRIGHT_MARK not in mit
    zlib = (dest / "rust-exc-1.0.0-standard-Zlib.txt").read_text()
    assert "the authors of exc" in zlib and "Altered source versions" in zlib
    assert (dest / "rust-asis-2.0.0-LICENSE_1_0.txt").read_text() == "Boost text\n"


def test_crate_licence_outside_the_allowlist_fails_the_build_naming_every_crate(tmp_path):
    gpl_url, gpl_body, gpl_lock = _crate("copyleft", "1.0.0", "MIT AND GPL-3.0-only", {"LICENSE": "x"})
    mpl_url, mpl_body, mpl_lock = _crate("weak", "2.1.0", "MPL-2.0", {"LICENSE": "x"})
    none_url, none_body, none_lock = _crate("unstated", "0.1.0", None, {"LICENSE": "x"})
    fine_url, fine_body, fine_lock = _crate("fine", "1.0.0", "MIT OR GPL-3.0-only", {"LICENSE": "ok"})
    # An unlisted license with no standard text here can't be given a text at all.
    odd_url, odd_body, odd_lock = _crate("odd", "1.0.0", "Unicode-3.0")
    lock = "\n".join([gpl_lock, mpl_lock, none_lock, fine_lock, odd_lock])
    pages = {gpl_url: gpl_body, mpl_url: mpl_body, none_url: none_body, fine_url: fine_body, odd_url: odd_body}

    with pytest.raises(bew.BuildError) as refused:
        bew.write_crate_licenses(lock, tmp_path / "licenses", tmp_path / "cache", _serving(pages))
    message = str(refused.value)
    for named in ("copyleft 1.0.0", "weak 2.1.0", "unstated 0.1.0", "odd 1.0.0"):
        assert named in message, named
    assert "fine 1.0.0" not in message


def test_crate_licence_expressions_pass_when_a_permissive_way_through_them_exists():
    # (expression, allowed): OR needs one allowed side, AND needs every side, an exception must be a listed one.
    table = [
        ("MIT", True), ("MIT/Apache-2.0", True), ("Apache-2.0 / MIT", True),
        ("(MIT OR Apache-2.0) AND Unicode-3.0", True), ("Apache-2.0 WITH LLVM-exception OR Apache-2.0 OR MIT", True),
        ("MIT OR Apache-2.0 OR LGPL-2.1-or-later", True), ("Unlicense OR MIT", True),
        ("GPL-3.0-only", False), ("MIT AND GPL-3.0-only", False), ("(MIT OR Apache-2.0) AND MPL-2.0", False),
        ("Apache-2.0 WITH GCC-exception-3.1", False),
    ]
    assert [(e, bew.spdx_allowed(bew.parse_spdx(e))) for e, _ in table] == table


def test_crate_licence_lock_with_a_source_other_than_crates_io_is_refused():
    git = ('[[package]]\nname = "forked"\nversion = "1.0.0"\n'
           'source = "git+https://example.invalid/forked#abc"\n')
    with pytest.raises(bew.BuildError, match="forked 1.0.0"):
        bew.lock_crates(git)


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
