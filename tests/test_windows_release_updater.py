"""The desktop app's latest.json (scripts/desktop_manifest.py, which the
release workflow's macos-publish job runs): both Macs and Windows when the
Windows job published its signed updater bundle, the Macs alone otherwise."""
import base64
import importlib.util
import json
import sys
from pathlib import Path

import pytest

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


def release(tmp_path, *, windows_kid=PRODUCTION, published=True):
    """The Mac builds' files, and the Windows job's hand-over when windows_kid is set."""
    mac = tmp_path / "desktop" / VERSION
    mac.mkdir(parents=True)
    for arch in dm.MAC_ARCHES:
        (mac / dm.mac_bundle(VERSION, arch)).write_bytes(b"bundle")
        (mac / f"{dm.mac_bundle(VERSION, arch)}.sig").write_text(signature(PRODUCTION))
    windows = tmp_path / "windows"
    if windows_kid is not None:
        windows.mkdir()
        (windows / dm.WINDOWS_STATUS).write_text(json.dumps({"version": VERSION, "published": published}))
        (windows / f"{dm.windows_installer(VERSION)}.sig").write_text(signature(windows_kid))
    return mac, windows


def run(tmp_path, mac, windows):
    out = tmp_path / "latest.json"
    code = dm.main(["--version", VERSION, "--notes", "brindle desktop 0.4.0", "--pub-date", "2026-12-06T00:00:00Z",
                    "--base", BASE + "/", "--pubkey", pubkey(PRODUCTION), "--mac-dir", str(mac),
                    "--arch", "aarch64", "--arch", "x86_64", "--windows-dir", str(windows), "--out", str(out)])
    return code, (json.loads(out.read_text()) if out.exists() else None)


def test_latest_json_names_both_macs_and_the_windows_installer(tmp_path):
    code, manifest = run(tmp_path, *release(tmp_path))
    assert code == 0
    assert manifest["version"] == VERSION
    assert manifest["platforms"] == {
        "darwin-aarch64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_aarch64.app.tar.gz"},
        "darwin-x86_64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_x86_64.app.tar.gz"},
        "windows-x86_64": {"signature": signature(PRODUCTION), "url": f"{BASE}/brindle_0.4.0_x64-setup.exe"},
    }


@pytest.mark.parametrize("windows", [
    {"windows_kid": None},                       # the Windows job failed or never handed a bundle over
    {"published": False},                        # built, not published (unsigned installer)
    {"windows_kid": OTHER},                      # signed with a key the installed apps don't trust
])
def test_a_windows_bundle_that_is_missing_or_unusable_leaves_a_valid_mac_only_manifest(tmp_path, windows, capsys):
    code, manifest = run(tmp_path, *release(tmp_path, **windows))
    assert code == 0
    assert set(manifest["platforms"]) == {"darwin-aarch64", "darwin-x86_64"}
    assert all(entry["signature"] == signature(PRODUCTION) for entry in manifest["platforms"].values())
    assert "::warning::" in capsys.readouterr().out


def test_a_mac_bundle_signed_with_another_key_writes_no_manifest(tmp_path):
    mac, windows = release(tmp_path)
    (mac / f"{dm.mac_bundle(VERSION, 'x86_64')}.sig").write_text(signature(OTHER))
    assert run(tmp_path, mac, windows) == (1, None)
