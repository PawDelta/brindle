"""scripts/build_engine_windows.py's logic that needs no Windows: its pinned
downloads, the engine's layout, signing what isn't signed, and the Windows
config overlay the release job's signing setup merges into; and
scripts/uninstall_windows.py's, what the uninstaller does to the engine."""
import hashlib
import importlib.util
import io
import json
import re
import shutil
import struct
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
spec = importlib.util.spec_from_file_location("uninstall_windows", ROOT / "scripts" / "uninstall_windows.py")
unw = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = unw
spec.loader.exec_module(unw)
spec = importlib.util.spec_from_file_location("release_update_check",
                                              ROOT / "scripts" / "windows" / "release_update_check.py")
ruc = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = ruc
spec.loader.exec_module(ruc)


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
    for rel, machine in (("python/python.exe", 0x8664), ("python/vcruntime140.dll", 0x8664),
                         ("python/DLLs/_ssl.PYD", 0x014C), ("bin/psmux.exe", 0xAA64)):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        _pe(tmp_path / rel, machine)
    for rel in ("python/Lib/os.py", "BUILD"):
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


def _pe_naming_a_signature(table_at: int, table_size: int, length: int) -> bytes:
    """A 64-bit PE image of `length` bytes whose header names a certificate table."""
    optional = bytearray(240)
    optional[0:2] = (0x20B).to_bytes(2, "little")
    optional[108:112] = (16).to_bytes(4, "little")              # NumberOfRvaAndSizes
    optional[144:152] = table_at.to_bytes(4, "little") + table_size.to_bytes(4, "little")
    coff = struct.pack("<HHIIIHH", 0x8664, 1, 0, 0, 0, len(optional), 0x22)  # AMD64, one section, an image
    head = b"MZ" + bytes(58) + (64).to_bytes(4, "little") + b"PE\0\0" + coff + bytes(optional) + bytes(40)
    return head + bytes(length - len(head))


def test_a_file_naming_a_signature_it_no_longer_carries_is_made_signable_and_a_carried_one_is_kept(tmp_path):
    # 0.6.18's Windows build: signtool refused python-build-standalone's stripped zlib1.dll (0x800700C1).
    stripped, carried = tmp_path / "python/DLLs/zlib1.dll", tmp_path / "python/DLLs/tk86t.dll"
    stripped.parent.mkdir(parents=True)
    stripped.write_bytes(_pe_naming_a_signature(table_at=1024, table_size=512, length=1024))
    carried.write_bytes(_pe_naming_a_signature(table_at=1024, table_size=512, length=1536))
    kept = carried.read_bytes()
    entry = 64 + 24 + 144       # where _pe_naming_a_signature puts the certificate table entry
    as_signed = {}      # what signtool is handed

    def execute(argv):
        as_signed.update({Path(p).name: Path(p).read_bytes() for p in argv[2:]})

    bew.sign_engine(tmp_path, {"cmd": "signtool.exe", "args": ["sign", "%1"]},
                    lambda files: {f: "Valid" if as_signed else "NotSigned" for f in files}, execute)
    assert as_signed["zlib1.dll"][entry:entry + 8] == bytes(8)
    assert as_signed["tk86t.dll"] == kept


def test_sign_commands_split_long_file_lists_and_keep_an_embedded_placeholder_per_file(monkeypatch):
    files = [Path(f"C:/engine/{name}.dll") for name in "abc"]
    monkeypatch.setattr(bew, "SIGN_BATCH_CHARS", 40)
    batches = bew.sign_argvs({"cmd": "st", "args": ["sign", "%1", "/q"]}, files)
    assert [argv[2:-1] for argv in batches] == [list(map(str, files[:2])), [str(files[2])]]
    assert all(argv[:2] == ["st", "sign"] and argv[-1] == "/q" for argv in batches)
    per_file = bew.sign_argvs({"cmd": "st", "args": ["sign", "/f:%1"]}, files)
    assert per_file == [["st", "sign", f"/f:{f}"] for f in files]


def test_staged_signing_prunes_tk_zlib_and_skips_non_pe_files(tmp_path):
    dlls = tmp_path / "python" / "DLLs"
    dlls.mkdir(parents=True)
    zlib = _pe(dlls / "zlib1.dll", 0x8664)
    native = _pe(dlls / "_ssl.PYD", 0x8664)
    data = dlls / "data.dll"
    data.write_bytes(native.read_bytes()[:70])  # MZ and PE magic, but no complete header.
    package = tmp_path / "python" / "Lib" / "site-packages" / "some_package"
    package.mkdir(parents=True)
    package_zlib = _pe(package / "zlib1.dll", 0x8664)

    bew.prune(tmp_path)
    assert set(bew.signed_files(tmp_path)) == {native, package_zlib}
    assert not zlib.exists()
    assert data.is_file()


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


def test_release_check_updates_the_previous_release_without_writing_the_old_builds_files(tmp_path):
    """The update check's plan: the new installer (as 7z extracts it) over an
    install whose old build runs, refused when it would write a file of it."""
    def files(root, tree):
        for rel, text in tree.items():
            (root / rel).parent.mkdir(parents=True, exist_ok=True)
            (root / rel).write_text(text)
        return root

    install = files(tmp_path / "install", {
        "brindle-desktop.exe": "old app", "uninstall.exe": "", "engine/BUILD": "aaaa\n",
        "engine/aaaa/BUILD": "aaaa\n", "engine/aaaa/python/python.exe": "", "engine/aaaa/bin/psmux.exe": "",
    })
    new_build = {"engine/BUILD": "bbbb\r\n", "engine/bbbb/BUILD": "bbbb\n", "engine/bbbb/python/python.exe": "",
                 "engine/bbbb/bin/psmux.exe": ""}
    payload = files(tmp_path / "payload", {"$PLUGINSDIR/nsis7z.dll": "", "Brindle-Desktop.EXE": "new app", **new_build})
    plan = ruc.plan_update(install, payload)
    assert (plan.old_build, plan.new_build, plan.problems, plan.in_use) == ("aaaa", "bbbb", [], [])
    assert plan.overwrites == ["brindle-desktop.exe", "engine/BUILD"]   # matched as Windows does, ignoring case
    # After the update: an app exe the silent install didn't replace is caught, though the new engine is there.
    updated = files(tmp_path / "updated", {"Brindle-Desktop.EXE": "old app", **new_build})
    assert ruc.not_installed(updated, payload) == ["Brindle-Desktop.EXE"]
    (updated / "Brindle-Desktop.EXE").write_text("new app")
    assert ruc.not_installed(updated, payload) == []

    # A new build that writes into the running build's folder, under its own id or another, is refused.
    same = files(tmp_path / "same", {"brindle-desktop.exe": "", "engine/BUILD": "aaaa\n",
                                     "engine/aaaa/python/python.exe": "", "engine/aaaa/bin/psmux.exe": ""})
    plan = ruc.plan_update(install, same)
    assert plan.in_use == ["engine/aaaa/bin/psmux.exe", "engine/aaaa/python/python.exe"]
    assert any("aaaa/bin/psmux.exe" in p for p in plan.problems) and any("BUILD id" in p for p in plan.problems)
    stray = files(tmp_path / "stray", {**new_build, "$INSTDIR/engine/AAAA/python/python.exe": ""})
    assert ruc.plan_update(install, stray).in_use == ["engine/aaaa/python/python.exe"]

    # The older build: the published release's installer for this architecture and another version, else built.
    site = "https://example.invalid/desktop"
    manifest = {"version": "0.9.0", "platforms": {"windows-x86_64": {"url": f"{site}/brindle_0.9.0_x64-setup.exe",
                                                                     "signature": "c2ln"}}}
    assert ruc.previous_release(manifest, "x86_64", "1.0.0", site) == (f"{site}/brindle_0.9.0_x64-setup.exe", "c2ln")
    assert ruc.previous_release(manifest, "aarch64", "1.0.0", site) is None   # no Windows ARM64 release yet
    assert ruc.previous_release(manifest, "x86_64", "0.9.0", site) is None    # this very version: not older
    assert ruc.previous_release(None, "x86_64", "1.0.0", site) is None        # no latest.json at all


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


def _pe(path, machine):
    """A PE header and one file-backed section for the requested machine."""
    image = bytearray(1024)
    image[:2] = b"MZ"
    struct.pack_into("<I", image, 60, 64)
    is_32_bit = machine == 0x014C
    optional_size = 224 if is_32_bit else 240
    struct.pack_into("<4sHHIIIHH", image, 64, b"PE\0\0", machine, 1, 0, 0, 0, optional_size, 2)
    struct.pack_into("<H", image, 88, 0x10B if is_32_bit else 0x20B)
    struct.pack_into("<I", image, 88 + optional_size - 132, 16)  # NumberOfRvaAndSizes
    struct.pack_into("<II", image, 88 + optional_size + 16, 512, 512)  # SizeOfRawData, PointerToRawData
    path.write_bytes(image)
    return path


def test_arm64_engine_takes_arm64_psmux_and_x86_64_python_and_is_never_the_cached_x64_build():
    x64, arm64 = bew.arch_for("x86_64-pc-windows-msvc"), bew.arch_for("aarch64-pc-windows-msvc")
    assert bew.arch_for("") == bew.arch_for(None) == x64   # no target: as before, x86_64
    assert (x64.python.machine, x64.psmux.machine) == ("x86_64", "x86_64")
    # Native psmux, x86_64 Python (emulated) until every locked dependency has a win_arm64 wheel.
    assert (arm64.python.machine, arm64.psmux.machine) == ("x86_64", "aarch64")
    assert arm64.psmux.sha256 != x64.psmux.sha256
    # One architecture's engine left in engine\ is rebuilt for the other, never bundled as it.
    assert bew.stamp_for("tree", None, arm64) != bew.stamp_for("tree", None, x64)
    with pytest.raises(bew.BuildError, match="i686-pc-windows-msvc"):
        bew.arch_for("i686-pc-windows-msvc")


def test_arm64_check_arch_refuses_an_executable_of_another_machine(tmp_path):
    arm64, x64 = _pe(tmp_path / "arm64.exe", 0xAA64), _pe(tmp_path / "x64.exe", 0x8664)
    (tmp_path / "text.exe").write_text("not a program")
    target = ["check-arch", "--target", "aarch64-pc-windows-msvc"]
    assert bew.main([*target, str(arm64)]) == 0
    assert bew.main([*target, str(arm64), str(x64)]) == 1
    assert bew.main([*target, str(tmp_path / "text.exe")]) == 1
    assert bew.main(["check-arch", str(x64)]) == 0   # no target: x86_64


def test_crate_licence_lock_with_a_source_other_than_crates_io_is_refused():
    git = ('[[package]]\nname = "forked"\nversion = "1.0.0"\n'
           'source = "git+https://example.invalid/forked#abc"\n')
    with pytest.raises(bew.BuildError, match="forked 1.0.0"):
        bew.lock_crates(git)


@pytest.mark.skipif(sys.platform == "win32", reason="exercise the Git Bash step on a POSIX runner")
@pytest.mark.variant("run the installer smoke check's shell version extraction against a coordinated RC bump")
def test_windows_smoke_rc_version(tmp_path):
    from packaging.version import Version

    job = yaml.safe_load((ROOT / ".github/workflows/app-release.yml").read_text())["jobs"]["windows"]
    smoke = next(step["run"] for step in job["steps"] if step.get("name") == "Smoke test the installer")
    assignment = next(line for line in smoke.splitlines() if line.strip().startswith("want="))
    rc = "1.2.3-rc.12"
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{rc}"\n')
    expected = bew.run(["bash", "-ec", assignment + '\necho "$want"'], cwd=tmp_path, capture=True)
    assert expected.strip() == f"brindle {Version(rc)}"


@pytest.mark.variant("the release workflow and the Windows config overlay are outside Python coverage")
def test_windows_release_builds_signs_and_smoke_tests_the_bundled_engine_before_publishing():
    overlay = json.loads((ROOT / "app/src-tauri/tauri.windows.conf.json").read_text())
    assert "build_engine_windows.py" in overlay["build"]["beforeBuildCommand"]
    resources = overlay["bundle"]["resources"]
    assert resources["engine"] == "engine"
    # The uninstaller's script and hooks, at the paths Tauri resolves from src-tauri.
    tauri_dir = ROOT / "app/src-tauri"
    script = {target: (tauri_dir / source).resolve() for source, target in resources.items()}["uninstall_windows.py"]
    assert script == ROOT / "scripts/uninstall_windows.py"
    hooks = (tauri_dir / overlay["bundle"]["windows"]["nsis"]["installerHooks"]).read_text()
    for macro in ("NSIS_HOOK_PREUNINSTALL", "NSIS_HOOK_POSTUNINSTALL"):
        body = hooks.split(f"!macro {macro}\n", 1)[1].split("!macroend", 1)[0]
        assert body.lstrip().startswith("${If} $UpdateMode <> 1"), macro   # never on an update
    # Each file the hooks embed is beside them: the folder is the hooks file's own, read at its top level.
    assert '!define BRINDLE_HOOKS_DIR "${__FILEDIR__}"\n' in hooks.split("!macro ", 1)[0]
    embedded = re.findall(r'File "/oname=[^"]*" "\$\{BRINDLE_HOOKS_DIR\}\\([^"]+)"', hooks)
    assert embedded and all((tauri_dir / name).is_file() for name in embedded), embedded
    # The installer is 32-bit, so the hooks run the x86 PowerShell: there Get-Process's .Path (and .MainModule)
    # is empty for an x64 or ARM64 process, and a script that checks it never finds the app.
    for name in (n for n in embedded if n.endswith(".ps1")):
        code = [line.split("#")[0] for line in (tauri_dir / name).read_text().splitlines()]
        assert not [line for line in code if re.search(r"\.(Path|MainModule)\b", line)], name
    job =yaml.safe_load((ROOT / ".github/workflows/app-release.yml").read_text())["jobs"]["windows"]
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
    # The update check, on both architectures, before signatures are verified or anything is handed
    # over to be published (desktop-publish publishes; this job has no bucket role).
    update = steps["Smoke test an update"]
    assert "scripts/windows/release_update_check.py" in update["run"] and "if" not in update
    assert (names.index("Build (NSIS installer)") < names.index("Smoke test the installer")
            < names.index("Smoke test an update")
            < names.index("Verify signatures") < names.index("Smoke test the uninstaller")
            < names.index("Updater entry (for latest.json)"))
    assert "steps.verify.outputs.verified == 'true'" in steps["Updater entry (for latest.json)"]["if"]


class _FakeWindows:
    """The processes as uninstall_windows.WindowsSystem sees them: pid -> (program, began).
    `after_listing` runs once the list is taken, as other processes come and go meanwhile."""

    def __init__(self, running, *, accepts=True, after_listing=None):
        self.running, self.accepts, self.after_listing = running, accepts, after_listing
        self.asked, self.ended = [], []

    def processes(self):
        listed = [(pid, image) for pid, (image, _) in self.running.items()]
        if self.after_listing:
            self.after_listing(self.running)
        return listed

    def open(self, pid):
        return _FakeProcess(self, pid) if pid in self.running else None

    def ask_to_stop(self, info):
        self.asked.append(info["pid"])
        if self.accepts:
            self.running.pop(info["pid"], None)
        return self.accepts


class _FakeProcess:
    def __init__(self, system, pid):
        self.system, self.pid = system, pid

    def image(self):
        return self.system.running.get(self.pid, (None, None))[0]

    def began(self):
        return self.system.running.get(self.pid, (None, None))[1]

    def end(self):
        self.system.ended.append(self.pid)
        self.system.running.pop(self.pid, None)
        return True

    def wait(self, seconds):
        return self.pid not in self.system.running

    def close(self):
        pass


def _installed(tmp_path):
    """An install with an update's two builds (the old one's daemon still running), a
    removal cut short, and a person's data; returns (install, profile, engines)."""
    install, profile = tmp_path / "Programs" / "brindle", tmp_path / "profile"
    engines = install / "engine"
    for rel in ("BUILD", "aaaa/python/python.exe", "aaaa/bin/psmux.exe", "0bbb/python/python.exe",
                "0bbb/bin/psmux.exe", ".sweep-0ccc-12/python/python312.dll"):
        (engines / rel).parent.mkdir(parents=True, exist_ok=True)
        (engines / rel).write_text("")
    for rel in (".brindle/brindle.db", ".brindle/brindle-github/connection", ".config/brindle/config/claude/x",
                ".config/gh/hosts.yml"):
        (profile / rel).parent.mkdir(parents=True, exist_ok=True)
        (profile / rel).write_text("")
    (profile / ".brindle/daemon.json").write_text(json.dumps({"pid": 10, "began": 111, "port": 4100, "token": "t"}))
    return install, profile, engines


def test_uninstall_stops_this_installs_daemon_and_psmux_and_removes_every_engine_folder(tmp_path):
    install, profile, engines = _installed(tmp_path)
    precious = tmp_path / "elsewhere" / "precious.txt"
    precious.parent.mkdir()
    precious.write_text("keep")
    (engines / "link").symlink_to(precious.parent, target_is_directory=True)
    system = _FakeWindows({
        10: (str(engines / "0bbb/python/python.exe"), 111),    # the old build's daemon
        11: (str(engines / "AAAA/bin/psmux.exe"), 5),          # Windows may spell it otherwise
        12: (str(engines / "0bbb/bin/psmux.exe"), 6),
        13: (str(engines / "aaaa/python/python.exe"), 7),      # this script itself
        14: ("C:/Users/p/.local/bin/claude.exe", 8),            # an agent: not the engine's
    })

    result = unw.uninstall(install, profile, True, system, own=13, keep=engines / "aaaa" / "python")
    assert system.asked == [10] and result.asked_daemon
    assert system.ended == [11, 12] == result.ended
    assert set(system.running) == {13, 14}
    # Every build's folder and the removal cut short are gone; only the Python running this is left
    # (the hook's RMDir /r takes it), and a link in there was removed, not what it led to.
    assert sorted(p.relative_to(engines).as_posix() for p in engines.rglob("*")) == [
        "aaaa", "aaaa/python", "aaaa/python/python.exe"]
    assert precious.read_text() == "keep"
    # Ticked: brindle's data goes, and nothing else in the profile.
    assert result.removed_data == [profile / ".brindle", profile / ".config/brindle"]
    assert sorted(p.relative_to(profile).as_posix() for p in profile.rglob("*")) == [
        ".config", ".config/gh", ".config/gh/hosts.yml"]


def test_uninstall_keeps_the_persons_data_unless_the_box_is_ticked(tmp_path, monkeypatch):
    monkeypatch.delenv("BRINDLE_HOME", raising=False)
    install, profile, engines = _installed(tmp_path)
    before = sorted(p.relative_to(profile).as_posix() for p in profile.rglob("*"))
    system = _FakeWindows({10: (str(engines / "aaaa/python/python.exe"), 111)})

    assert unw.main(["--install", str(install), "--profile", str(profile)], system=system) == 0
    assert system.asked == [10] and not engines.exists()
    assert sorted(p.relative_to(profile).as_posix() for p in profile.rglob("*")) == before


def test_uninstall_leaves_another_installs_processes_and_ones_it_cannot_tell_running(tmp_path):
    install, profile, engines = _installed(tmp_path)
    other = tmp_path / "Programs" / "brindle-2" / "engine" / "aaaa"
    running = {
        10: (str(other / "python/python.exe"), 111),            # daemon.json's daemon, another install's
        21: (str(other / "bin/psmux.exe"), 2),
        22: (str(engines / "aaaa/bin/psmux.exe"), 3),            # ends before it is opened, its pid reused
        23: (str(engines.parent / "engine2/bin/psmux.exe"), 4),  # a sibling folder, not inside this one
    }

    def pid_reused(now):
        now[22] = (str(other / "bin/psmux.exe"), 9)

    system = _FakeWindows(running, after_listing=pid_reused)
    result = unw.uninstall(install, profile, False, system, own=1)
    assert system.asked == [] and not result.asked_daemon
    assert system.ended == [] and set(system.running) == {10, 21, 22, 23}

    # This install's program, but not the process that wrote daemon.json (another began): not asked.
    system = _FakeWindows({10: (str(engines / "aaaa/python/python.exe"), 999)}, accepts=True)
    assert not unw.stop_daemon(engines, profile / ".brindle", system) and system.asked == []
    # The processes can't be listed: none is ended.
    system.processes = lambda: None
    assert unw.stop_engine_processes(engines, system, own=1) == [] and system.ended == []
