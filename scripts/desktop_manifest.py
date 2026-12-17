#!/usr/bin/env python3
"""desktop_manifest.py: the desktop app's updater manifest (latest.json), as
the release workflow's `desktop-publish` job (a tag's) and `release-publish`
job (a staff build's) write it, here so it can be built and tested off CI.
Standard library only: the jobs run it with the runner's python3.

One manifest names every platform's updater bundle, under the Tauri updater's
`{os}-{arch}` keys:

  darwin-aarch64, darwin-x86_64   each Mac build's brindle_<v>_<arch>.app.tar.gz
                                  and its .sig, from --mac-dir (required: no
                                  manifest without them)
  windows-x86_64, windows-aarch64 each Windows build's NSIS installer,
                                  brindle_<v>_x64-setup.exe and
                                  brindle_<v>_arm64-setup.exe (Tauri's names),
                                  which its `windows` job hands over in
                                  --windows-dir with its .sig only once its
                                  Authenticode signature verified
                                  (windows-<arch>.status.json, signed); the
                                  `windows` job publishes nothing itself

Every signature must be the minisign signature of the key --pubkey names (a
tag's production key, tauri.conf.json's plugins.updater.pubkey; a staff
build's staff key, app/src-tauri/staff-updater.pub): Tauri's .sig file is
the base64 of a minisign signature box, its key id in bytes 2..10 of the
signature line, as the public key box carries it. A Mac bundle that is missing
or signed with another key is an error, and no manifest is written.

A Windows build that failed, was not signed, is of another version, or was
signed with another key: with --require-windows (a tag's: every architecture
publishes, or none) an error, and no manifest is written; without it (a staff
build's) it is left out alone, with a warning saying why, leaving a valid
manifest of the Macs and the other Windows build, if that one is usable.

The files are named with --name (default: the version): a staff build's
version carries a '+' (<v>+release.<run>.<sha12>) that its published names
replace with '-' (release_publish.mjs identity).

--stage-windows copies each installer the manifest names, and its .sig, into
--mac-dir, whose files the job uploads before the manifest, so the manifest
never names a file that isn't there.

Usage:
  python3 scripts/desktop_manifest.py --version V [--name N] --notes TEXT
      --pub-date DATE --base URL --pubkey KEY --mac-dir DIR
      [--arch aarch64 --arch x86_64] [--windows-dir DIR [--stage-windows]
      [--require-windows]] --out FILE
"""
from __future__ import annotations

import argparse
import base64
import binascii
import json
import shutil
import sys
from pathlib import Path

MAC_ARCHES = ("aarch64", "x86_64")
# The Tauri updater's {arch} of each Windows build -> the arch in its NSIS installer's name.
WINDOWS_ARCHES = {"x86_64": "x64", "aarch64": "arm64"}


class ManifestError(Exception):
    """A manifest that must not be written."""


def mac_bundle(version: str, arch: str) -> str:
    return f"brindle_{version}_{arch}.app.tar.gz"


def windows_installer(version: str, arch: str = "x86_64") -> str:
    return f"brindle_{version}_{WINDOWS_ARCHES[arch]}-setup.exe"


def windows_status(arch: str) -> str:
    """The status file each Windows build hands over beside its .sig."""
    return f"windows-{arch}.status.json"


def key_id(box: str) -> bytes:
    """The minisign key id of `box`: a Tauri public key or .sig, each the
    base64 of a minisign box whose second line is the base64 of 2 algorithm
    bytes, the 8-byte key id and the key or signature."""
    try:
        lines = base64.b64decode(box.strip(), validate=True).decode("utf-8").splitlines()
        raw = base64.b64decode(lines[1].strip(), validate=True)
    except (binascii.Error, UnicodeDecodeError, IndexError) as e:
        raise ValueError(f"not a minisign box ({e})") from None
    if len(raw) < 10:
        raise ValueError("not a minisign box (too short)")
    return raw[2:10]


def signature_of(path: Path, want: bytes) -> str:
    """The signature in `path`, if it is one by the key whose id is `want`."""
    if not path.is_file():
        raise ValueError(f"no {path.name}")
    signature = path.read_text(encoding="utf-8").strip()
    try:
        got = key_id(signature)
    except ValueError as e:
        raise ValueError(f"{path.name} is {e}") from None
    if got != want:
        raise ValueError(f"{path.name} is signed with key {got[::-1].hex().upper()}, not the updater key {want[::-1].hex().upper()}")
    return signature


def mac_entry(mac_dir: Path, name: str, arch: str, base: str, want: bytes) -> dict:
    bundle = mac_bundle(name, arch)
    if not (mac_dir / bundle).is_file():
        raise ManifestError(f"no {arch} updater bundle {bundle}")
    try:
        signature = signature_of(mac_dir / f"{bundle}.sig", want)
    except ValueError as e:
        raise ManifestError(f"the {arch} updater bundle: {e}") from None
    return {"signature": signature, "url": f"{base}/{bundle}"}


def windows_entry(windows_dir: Path | None, version: str, name: str, base: str, want: bytes,
                  arch: str = "x86_64") -> tuple[dict | None, str | None]:
    """The `arch` Windows build's entry, or None and why it is left out: the
    installer must be handed over in `windows_dir` with a verified Authenticode
    signature (status signed) and its updater signature."""
    if windows_dir is None or not windows_dir.is_dir():
        return None, "no Windows updater bundle was handed over"
    status_name = windows_status(arch)
    try:
        status = json.loads((windows_dir / status_name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, f"no readable {status_name}"
    if not isinstance(status, dict) or status.get("version") != version:
        return None, f"the Windows {arch} build is not {version}"
    installer = windows_installer(name, arch)
    if status.get("signed") is not True:
        return None, f"the Windows {arch} installer's Authenticode signature did not verify"
    if not (windows_dir / installer).is_file():
        return None, f"no Windows installer {installer} was handed over"
    try:
        signature = signature_of(windows_dir / f"{installer}.sig", want)
    except ValueError as e:
        return None, f"the Windows {arch} updater bundle: {e}"
    return {"signature": signature, "url": f"{base}/{installer}"}, None


def build(*, version: str, notes: str, pub_date: str, base: str, pubkey: str, mac_dir: Path,
          arches: list[str], windows_dir: Path | None = None, name: str | None = None,
          require_windows: bool = False) -> tuple[dict, list[str]]:
    """The manifest and its warnings. Raises ManifestError when it must not be written."""
    if not arches or any(arch not in MAC_ARCHES for arch in arches):
        raise ManifestError(f"Mac architectures must be among {', '.join(MAC_ARCHES)}, got {arches}")
    try:
        want = key_id(pubkey)
    except ValueError as e:
        raise ManifestError(f"the updater public key is {e}") from None
    name = name or version
    base = base.rstrip("/")
    platforms = {f"darwin-{arch}": mac_entry(mac_dir, name, arch, base, want) for arch in arches}
    warnings = []
    for arch in WINDOWS_ARCHES:
        windows, why = windows_entry(windows_dir, version, name, base, want, arch)
        if windows is None and require_windows:
            raise ManifestError(f"windows-{arch}: {why}")
        if windows is None:
            warnings.append(f"latest.json leaves out windows-{arch}: {why}")
        else:
            platforms[f"windows-{arch}"] = windows
    return {"version": version, "notes": notes, "pub_date": pub_date, "platforms": platforms}, warnings


def stage_windows_files(windows_dir: Path, mac_dir: Path, name: str, arches: list[str]) -> None:
    """The installers the manifest names and their .sig, beside the Mac files."""
    for arch in arches:
        installer = windows_installer(name, arch)
        for file in (installer, f"{installer}.sig"):
            shutil.copyfile(windows_dir / file, mac_dir / file)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--version", required=True)
    parser.add_argument("--name", help="the version as the files are named (default: --version)")
    parser.add_argument("--notes", required=True)
    parser.add_argument("--pub-date", required=True)
    parser.add_argument("--base", required=True, help="the URL the version's files are published under")
    parser.add_argument("--pubkey", required=True, help="the updater public key (base64) every signature must be by")
    parser.add_argument("--mac-dir", required=True, type=Path)
    parser.add_argument("--arch", action="append", dest="arches")
    parser.add_argument("--windows-dir", type=Path)
    parser.add_argument("--stage-windows", action="store_true",
                        help="copy each installer the manifest names, and its .sig, into --mac-dir")
    parser.add_argument("--require-windows", action="store_true",
                        help="every Windows architecture must be usable: no manifest otherwise")
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args(argv)
    name = args.name or args.version
    try:
        manifest, warnings = build(
            version=args.version, notes=args.notes, pub_date=args.pub_date, base=args.base,
            pubkey=args.pubkey, mac_dir=args.mac_dir, arches=args.arches or list(MAC_ARCHES),
            windows_dir=args.windows_dir, name=name, require_windows=args.require_windows)
    except ManifestError as e:
        print(f"::error::{e}: no latest.json")
        return 1
    for warning in warnings:
        print(f"::warning::{warning}")
    if args.stage_windows:
        # Before the manifest is written: it names only what is beside it.
        stage_windows_files(args.windows_dir, args.mac_dir, name,
                            [arch for arch in WINDOWS_ARCHES if f"windows-{arch}" in manifest["platforms"]])
    args.out.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    print(args.out.read_text(encoding="utf-8"), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
