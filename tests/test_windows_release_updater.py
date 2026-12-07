"""The desktop app's latest.json (scripts/desktop_manifest.py, which the
release workflow's macos-publish job runs): both Macs and each Windows
architecture (x64, arm64) whose job published its signed updater bundle; one
that didn't is left out alone, never taking the others with it.
And a staff build's (release-publish, --stage-windows): the Mac and the
installer the Windows job handed over, by the staff key, or the Mac alone.
And the stable feed's rollback (app/scripts/feed_rollback.mjs), which must
keep the release's Windows installers."""
import base64
import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("desktop_manifest", ROOT / "scripts" / "desktop_manifest.py")
dm = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = dm
spec.loader.exec_module(dm)

VERSION = "0.4.0"
BASE = "https://getbrindle.io/downloads/desktop/0.4.0"
PRODUCTION = bytes.fromhex("753e33f87f2254ab")   # tauri.conf.json's key, AB54227FF8333E75
OTHER = bytes.fromhex("0102030405060708")


def box(*lines: str) -> str:
    return base64.b64encode(("\n".join(lines) + "\n").encode()).decode()


def pubkey(kid: bytes) -> str:
    return box("untrusted comment: minisign public key", base64.b64encode(b"Ed" + kid + bytes(32)).decode())


def signature(kid: bytes) -> str:
    return box("untrusted comment: signature from tauri secret key",
               base64.b64encode(b"ED" + kid + bytes(64)).decode(),
               "trusted comment: timestamp:1\tfile:x", base64.b64encode(bytes(64)).decode())


def hand_over(windows, arch, version, name, kid, **status):
    """One Windows build's hand-over (its matrix leg's artifact, merged into `windows`)."""
    windows.mkdir(exist_ok=True)
    (windows / dm.windows_status(arch)).write_text(json.dumps({"version": version, **status}))
    (windows / f"{dm.windows_installer(name, arch)}.sig").write_text(signature(kid))


def release(tmp_path, *, windows_kid=PRODUCTION, published=True, arm64_kid=None, arm64_published=True):
    """The Mac builds' files, and each Windows build's hand-over when its kid is set."""
    mac = tmp_path / "desktop" / VERSION
    mac.mkdir(parents=True)
    for arch in dm.MAC_ARCHES:
        (mac / dm.mac_bundle(VERSION, arch)).write_bytes(b"bundle")
        (mac / f"{dm.mac_bundle(VERSION, arch)}.sig").write_text(signature(PRODUCTION))
    windows = tmp_path / "windows"
    if windows_kid is not None:
        hand_over(windows, "x86_64", VERSION, VERSION, windows_kid, published=published)
    if arm64_kid is not None:
        hand_over(windows, "aarch64", VERSION, VERSION, arm64_kid, published=arm64_published)
    return mac, windows


def run(tmp_path, mac, windows):
    out = tmp_path / "latest.json"
    code = dm.main(["--version", VERSION, "--notes", "brindle desktop 0.4.0", "--pub-date", "2026-12-06T00:00:00Z",
                    "--base", BASE + "/", "--pubkey", pubkey(PRODUCTION), "--mac-dir", str(mac),
                    "--arch", "aarch64", "--arch", "x86_64", "--windows-dir", str(windows), "--out", str(out)])
    return code, (json.loads(out.read_text()) if out.exists() else None)


@pytest.mark.variant("the main path: every entry's name, URL and signature (the failure tests run the same lines)")
def test_latest_json_names_both_macs_and_both_windows_installers_x64_and_arm64(tmp_path):
    code, manifest = run(tmp_path, *release(tmp_path, arm64_kid=PRODUCTION))
    assert code == 0
    assert manifest["version"] == VERSION
    assert manifest["platforms"] == {
        "darwin-aarch64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_aarch64.app.tar.gz"},
        "darwin-x86_64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_x86_64.app.tar.gz"},
        "windows-x86_64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_x64-setup.exe"},
        "windows-aarch64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_arm64-setup.exe"},
    }


@pytest.mark.variant("one Windows build left out must not take the other with it (all-or-nothing Windows)")
def test_an_unusable_arm64_windows_build_leaves_x64_and_the_macs(tmp_path):
    # The ARM64 leg built but was signed with a key the installed apps don't trust; x64 handed over fine.
    code, manifest = run(tmp_path, *release(tmp_path, arm64_kid=OTHER))
    assert code == 0
    assert set(manifest["platforms"]) == {"darwin-aarch64", "darwin-x86_64", "windows-x86_64"}


@pytest.mark.parametrize("windows", [
    # The Windows job failed or never handed a bundle over.
    pytest.param({"windows_kid": None}, marks=pytest.mark.variant("a tagged feed with no Windows hand-over stays Mac-only")),
    {"published": False},                        # built, not published (unsigned installer)
    # Signed with a key the installed apps don't trust.
    pytest.param({"windows_kid": OTHER}, marks=pytest.mark.variant("no Windows build usable at all still leaves a valid Mac feed")),
])
def test_a_windows_bundle_that_is_missing_or_unusable_leaves_a_valid_mac_only_manifest(tmp_path, windows, capsys):
    code, manifest = run(tmp_path, *release(tmp_path, **windows))
    assert code == 0
    assert set(manifest["platforms"]) == {"darwin-aarch64", "darwin-x86_64"}
    assert all(entry["signature"] == signature(PRODUCTION) for entry in manifest["platforms"].values())
    assert "::warning::" in capsys.readouterr().out


STAFF_VERSION = "0.4.0+release.42.0123456789ab"
STAFF_NAME = "0.4.0-release.42.0123456789ab"   # the published names have no '+'
STAFF_BASE = "https://getbrindle.io/downloads/desktop/release/42.1-0123456789ab"
STAFF = bytes.fromhex("11a10b5b25f94474")       # app/src-tauri/staff-updater.pub's key id


def staff_release(tmp_path, *, windows_kid=STAFF, signed=True, installer=True):
    """A staff build: the Mac's files, and the windows job's hand-over (the
    installer itself, unpublished) when windows_kid is set."""
    mac = tmp_path / "desktop" / STAFF_NAME
    mac.mkdir(parents=True)
    (mac / dm.mac_bundle(STAFF_NAME, "aarch64")).write_bytes(b"bundle")
    (mac / f"{dm.mac_bundle(STAFF_NAME, 'aarch64')}.sig").write_text(signature(STAFF))
    windows = tmp_path / "windows"
    if windows_kid is not None:
        hand_over(windows, "x86_64", STAFF_VERSION, STAFF_NAME, windows_kid, published=False, signed=signed)
        if installer:
            (windows / dm.windows_installer(STAFF_NAME)).write_bytes(b"installer")
    return mac, windows


def run_staff(mac, windows):
    """release-publish's call: the manifest beside the Mac files it uploads first."""
    out = mac / "latest.json"
    code = dm.main(["--version", STAFF_VERSION, "--name", STAFF_NAME, "--notes", "brindle desktop staff",
                    "--pub-date", "2026-12-06T00:00:00Z", "--base", STAFF_BASE, "--pubkey", pubkey(STAFF),
                    "--mac-dir", str(mac), "--arch", "aarch64", "--windows-dir", str(windows), "--stage-windows",
                    "--out", str(out)])
    return code, (json.loads(out.read_text()) if out.exists() else None)


def test_staff_manifest_names_the_mac_and_the_windows_installer_beside_it(tmp_path):
    mac, windows = staff_release(tmp_path)
    code, manifest = run_staff(mac, windows)
    assert code == 0
    assert manifest["version"] == STAFF_VERSION
    installer = f"brindle_{STAFF_NAME}_x64-setup.exe"
    assert manifest["platforms"] == {
        "darwin-aarch64": {"signature": signature(STAFF), "url": f"{STAFF_BASE}/brindle_{STAFF_NAME}_aarch64.app.tar.gz"},
        "windows-x86_64": {"signature": signature(STAFF), "url": f"{STAFF_BASE}/{installer}"},
    }
    # Every file the manifest names is in the directory uploaded before it.
    assert all((mac / entry["url"].rsplit("/", 1)[1]).is_file() for entry in manifest["platforms"].values())
    assert (mac / f"{installer}.sig").read_text() == signature(STAFF)


@pytest.mark.parametrize("windows", [
    # The Windows job failed or handed nothing over: nothing is staged beside the Mac.
    pytest.param({"windows_kid": None}, marks=pytest.mark.variant("a staff feed with no Windows hand-over stays Mac-only")),
    {"signed": False},              # its Authenticode signature did not verify
    {"installer": False},           # the signature without the installer it is for
    # Updater-signed with the production key: a staff build must be by the staff key.
    pytest.param({"windows_kid": PRODUCTION}, marks=pytest.mark.variant("the production key is refused for a staff Windows build")),
])
def test_staff_windows_missing_or_unusable_leaves_a_mac_only_staff_manifest(tmp_path, windows, capsys):
    mac, windows_dir = staff_release(tmp_path, **windows)
    code, manifest = run_staff(mac, windows_dir)
    assert code == 0
    assert set(manifest["platforms"]) == {"darwin-aarch64"}
    assert not (mac / dm.windows_installer(STAFF_NAME)).exists()
    assert "::warning::" in capsys.readouterr().out


def minisign_key():
    """A real minisign key pair: tauri.conf.json's pubkey form, and a signer making a .sig of some bytes."""
    private = Ed25519PrivateKey.generate()
    public = private.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    kid = bytes(8)

    def line(raw):
        return base64.b64encode(raw).decode()

    def sign(data):
        sig = private.sign(hashlib.blake2b(data).digest())
        trusted = "timestamp:1\tfile:x"
        return box("untrusted comment: signature from tauri secret key", line(b"ED" + kid + sig),
                   f"trusted comment: {trusted}", line(private.sign(sig + trusted.encode())))

    return box("untrusted comment: minisign public key", line(b"Ed" + kid + public)), sign


@pytest.mark.variant("runs feed_rollback.mjs, which Python coverage can't see: a rollback dropping Windows entries")
def test_feed_rollback_keeps_the_releases_windows_installers_beside_the_macs(tmp_path):
    # The script as app-feed-rollback.yml runs it, beside a tauri.conf.json with a key this test can sign for.
    key, sign = minisign_key()
    script = tmp_path / "scripts" / "feed_rollback.mjs"
    script.parent.mkdir()
    shutil.copyfile(ROOT / "app" / "scripts" / "feed_rollback.mjs", script)
    (tmp_path / "src-tauri").mkdir()
    (tmp_path / "src-tauri" / "tauri.conf.json").write_text(json.dumps({"plugins": {"updater": {"pubkey": key}}}))
    published = tmp_path / "published"
    published.mkdir()
    names = {f"darwin-{arch}": dm.mac_bundle(VERSION, arch) for arch in dm.MAC_ARCHES}
    names |= {f"windows-{arch}": dm.windows_installer(VERSION, arch) for arch in dm.WINDOWS_ARCHES}
    for name in names.values():
        (published / name).write_bytes(name.encode())
        (published / f"{name}.sig").write_text(sign(name.encode()))
    site = "https://getbrindle.io/downloads/desktop"
    subprocess.run([shutil.which("node"), str(script), VERSION, site, str(published)], check=True, capture_output=True)
    manifest = json.loads((published / "latest.json").read_text())
    assert manifest["rollback"] is True
    assert manifest["platforms"] == {
        platform: {"signature": sign(name.encode()), "url": f"{site}/{VERSION}/{name}"}
        for platform, name in names.items()
    }


def test_a_mac_bundle_signed_with_another_key_writes_no_manifest(tmp_path):
    mac, windows = release(tmp_path)
    (mac / f"{dm.mac_bundle(VERSION, 'x86_64')}.sig").write_text(signature(OTHER))
    assert run(tmp_path, mac, windows) == (1, None)
