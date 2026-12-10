#!/usr/bin/env python3
r"""build_engine_windows.py: build the engine the Windows app carries, into
app/src-tauri/engine/<BUILD>/ (installed beside brindle.exe as engine\<BUILD>\,
see tauri.windows.conf.json, which runs this before every Windows `tauri
build`), as app/scripts/build_engine.sh builds the Mac app's, with
app/src-tauri/engine/BUILD naming it:

  python\         python-build-standalone's CPython 3.12 (install_only_stripped),
                  with brindle and its uv.lock-pinned dependencies installed
                  into its Lib\site-packages: x86_64 for both architectures
                  for now (ARCHES says why)
  bin\psmux.exe   psmux, which runs the agents' panes on Windows (tmux's place),
                  from its GitHub release zip, of the app's architecture
  BUILD           this build's id (its inputs' hash): the app runs the engine
                  as python\python.exe -I -B -X brindle-build=<BUILD> -m brindle
                  (native_engine::start_command), so it knows a daemon of this
                  build from an older one's
  licenses\       Python's and psmux's licenses, and the license texts of the
                  Rust crates psmux.exe links (psmux's Cargo.lock at its tag,
                  each crate fetched and checked against the lock's checksum;
                  a license not on the permissive allowlist fails the build),
                  for the app's third-party notices (app/scripts/notices.mjs);
                  the Python packages keep theirs in their *.dist-info

The app takes engine\<the BUILD engine\BUILD names>\ for its own when its
python\python.exe is there (native_engine::bundled_engine_at), puts its bin
first on the daemon's PATH (so the engine finds this psmux), and never offers
the first run's install.

Why a folder per build: an app update (Tauri's NSIS installer, /UPDATE) stops
only brindle.exe and writes the new version's files over the old install,
never deleting the old version's. The daemon (python.exe, --idle-exit) and the
agents' psmux servers outlive the app, and Windows won't overwrite a running
file. So each build's files are where no earlier build's are: the update writes
a new folder beside the one still running and overwrites only engine\BUILD,
which nothing keeps open. The new app then has the old build's daemon pause
its sessions and starts its own, which resumes them; an old build's folder is
removed once nothing runs from it (native_engine::sweep).

brindle comes from this same checkout (BRINDLE_SRC, default the repo's root) at
BRINDLE_REF (default HEAD, so uncommitted engine changes aren't in it): only the
engine's own paths, exported with `git archive`. The build is keyed on those
paths' trees, not the commit. Downloads are pinned by sha256 (a download that
doesn't match is refused) and cached, in app/src-tauri/target/engine-build/. A
second run with the same inputs does nothing (engine\<BUILD>\.stamp); --force
rebuilds.

Signing: Tauri signs the app's exe and its installer, not the resources. When
tauri.windows.conf.json has a bundle.windows.signCommand (the release job's
signing setup merges one in with `sign-config`), every PE .exe, .dll and .pyd of
the engine without a valid Authenticode signature is signed with that same
command, and each must then verify, or the build fails.

Architecture: the app's, as Tauri passes it to its beforeBuildCommand
(TAURI_ENV_TARGET_TRIPLE: x86_64-pc-windows-msvc or aarch64-pc-windows-msvc),
or --target; x86_64 when neither says. ARCHES has each one's pins, and the
build refuses a python.exe or psmux.exe of another machine than its pin's.

Usage:
  python scripts/build_engine_windows.py [--force] [--target TRIPLE]
  python scripts/build_engine_windows.py sign-config < sign-command.json
      merges {"bundle": {"windows": {"signCommand": <stdin's JSON>}}} into
      tauri.windows.conf.json, keeping what is there
  python scripts/build_engine_windows.py check-arch --target TRIPLE FILE...
      fails unless every FILE is a Windows executable of TRIPLE's machine
      (the release job's check of the app exe it built)
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import tomllib
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
OUT = APP / "src-tauri" / "engine"
CONF = APP / "src-tauri" / "tauri.windows.conf.json"
# This checkout's own, as build_engine.sh's: the build deletes and recreates its staging here.
WORK = APP / "src-tauri" / "target" / "engine-build"
X86_64 = "x86_64-pc-windows-msvc"
AARCH64 = "aarch64-pc-windows-msvc"
# What the engine's wheel is built from: everything else in the repo is the app's.
ENGINE_PATHS = ("src", "pyproject.toml", "uv.lock", "README.md", "LICENSE", "SCHEDULE-A")
# Seconds a download may go without data before it fails (the release job's
# Build step gives the whole build a second try).
DOWNLOAD_PATIENCE = 120


@dataclass(frozen=True)
class Download:
    name: str
    version: str
    url: str
    sha256: str
    # A download whose program the engine runs: its machine ("x86_64" or "aarch64").
    machine: str = ""

    @property
    def file(self) -> str:
        return self.url.rsplit("/", 1)[-1]


PY_VERSION = "3.12.15"
PY_RELEASE = "20261003"


def _python(target: str, sha256: str) -> Download:
    return Download(
        "python", f"{PY_VERSION}+{PY_RELEASE}",
        "https://github.com/astral-sh/python-build-standalone/releases/download/"
        f"{PY_RELEASE}/cpython-{PY_VERSION}+{PY_RELEASE}-{target}-install_only_stripped.tar.gz",
        sha256, target.split("-", 1)[0],
    )


PYTHON_X86_64 = _python(X86_64, "6fba7f2ae506facf41d457ea8293c7497910a675c69a4e954875169410a50402")
# Pinned for the day the ARM64 engine can be native (ARCHES): no build uses it yet.
PYTHON_AARCH64 = _python(AARCH64, "b39c6c3aac8a88ae42fd4f2ca5a832d1e78b55506f33f0498de4dd6fc38b5162")
PSMUX_VERSION = "3.4.0"


def _psmux(name: str, machine: str, sha256: str) -> Download:
    return Download(
        "psmux", PSMUX_VERSION,
        f"https://github.com/psmux/psmux/releases/download/v{PSMUX_VERSION}/psmux-v{PSMUX_VERSION}-windows-{name}.zip",
        sha256, machine,
    )


PSMUX_X64 = _psmux("x64", "x86_64", "a66b6be7c13c6fa0dc3660a267b9e34eaa91a4eb7f07fbd55a0468018bd0f721")
PSMUX_ARM64 = _psmux("arm64", "aarch64", "b123398e3b37408032bc268b4da6e7a6eab5b56461e0c3414914513a57a7a5cf")


@dataclass(frozen=True)
class Arch:
    """What the engine of an app built for `target` is made of."""
    target: str
    python: Download
    psmux: Download


ARCHES = {
    X86_64: Arch(X86_64, PYTHON_X86_64, PSMUX_X64),
    # The ARM64 app: its own shell and psmux are native, but the engine's
    # Python stays x86_64, which Windows on ARM runs under emulation, as
    # scripts/install.ps1 and native_engine::INSTALL_SCRIPT install it there:
    # loro (uv.lock: 1.17.1) has no win_arm64 wheel in any release, nor has
    # cryptography 50.0.1, and the release job builds nothing from source.
    # Once every locked dependency has one, PYTHON_AARCH64 here makes it native.
    AARCH64: Arch(AARCH64, PYTHON_X86_64, PSMUX_ARM64),
}
# Each PE file's COFF machine (its header's Machine field), by its name here.
PE_MACHINES = {0x8664: "x86_64", 0xAA64: "aarch64", 0x014C: "x86"}

# psmux.exe statically links the Rust crates its Cargo.lock names; MIT and
# Apache-2.0 want each one's copyright and license text to ship with the binary.
# The lock is psmux's own, at the tag the release zip was built from (its
# sha256 pinned like the zip's), and it can't be told which of those crates a
# Windows build leaves out without cargo resolving it (cargo tree --target), so
# every registry crate in it gets its text.
PSMUX_LOCK = Download(
    "psmux-cargo-lock", PSMUX_VERSION,
    f"https://raw.githubusercontent.com/psmux/psmux/v{PSMUX_VERSION}/Cargo.lock",
    "36d4f0b7c3a141c1baab7b9d1a1810a654d2438a7d084e4ff28a9657a97b6164",
)
# The two crates the lock has no source for are psmux's own vendored forks of
# other people's work; their license files are in psmux's repo at that tag.
PSMUX_VENDORED = (
    Download("portable-pty-psmux", PSMUX_VERSION,
             f"https://raw.githubusercontent.com/psmux/psmux/v{PSMUX_VERSION}/crates/portable-pty-psmux/LICENSE.md",
             "191c46fcf52061382b1c51a70311eb9081381cc158e5899f3739473a9432185b"),
    Download("vt100-psmux", PSMUX_VERSION,
             f"https://raw.githubusercontent.com/psmux/psmux/v{PSMUX_VERSION}/crates/vt100-psmux/LICENSE",
             "53a04b0a11073f3d0183c31a4b7bdf9a3f68d453adeec136e59e5a9d9a554370"),
)
CRATES_REGISTRY = "registry+https://github.com/rust-lang/crates.io-index"
CRATE_URL = "https://static.crates.io/crates/{name}/{name}-{version}.crate"
# The licenses a linked crate may be under (an SPDX expression passes when one
# OR side does and every AND side does): permissive ones only, no copyleft.
ALLOWED_LICENSES = frozenset({
    "MIT", "MIT-0", "Apache-2.0", "BSD-2-Clause", "BSD-3-Clause", "ISC", "Zlib", "Unlicense", "0BSD", "CC0-1.0",
    "BSL-1.0", "Unicode-3.0", "Unicode-DFS-2016", "WTFPL",
})
ALLOWED_EXCEPTIONS = frozenset({"LLVM-exception"})
# The standard text of a license, for a crate that ships none (one file per SPDX id).
STANDARD_TEXTS = Path(__file__).resolve().parent / "engine_licenses"
# Where a standard text has the crate's copyright line.
COPYRIGHT_MARK = "@@COPYRIGHT@@"
CRATE_LICENSE_FILE = re.compile(r"^(licen[cs]e|copying|notice|copyright|unlicense)", re.IGNORECASE)
CRATE_FETCHES = 8

# The files a complete engine has, from its root (the app needs the first two
# and BUILD; the notices need the licenses).
PARTS = (
    "python/python.exe",
    "python/Lib/site-packages/brindle/__init__.py",
    "bin/psmux.exe",
    "BUILD",
    "licenses/python.txt",
    "licenses/psmux.txt",
)
# What the engine never uses: Tk, IDLE, the bundled pip, headers, import
# libraries, the test extension modules, and uv's console-script launchers
# (they name the staging interpreter's absolute path: the app runs
# python.exe -m brindle).
PRUNE = (
    "python/include", "python/libs", "python/tcl", "python/Scripts",
    "python/Lib/idlelib", "python/Lib/tkinter", "python/Lib/turtledemo", "python/Lib/turtle.py",
    "python/Lib/ensurepip", "python/DLLs/_tkinter.pyd", "python/DLLs/tcl86t.dll", "python/DLLs/tk86t.dll",
    "python/DLLs/zlib1.dll",  # Tcl/Tk's DLL. CPython builds its own zlib module separately.
)
PRUNE_GLOBS = ("python/DLLs/_test*.pyd", "python/DLLs/_ctypes_test.pyd", "python/Lib/site-packages/pip*")
# The file types to check for PE images.
SIGNED_SUFFIXES = (".exe", ".dll", ".pyd")
# The most characters of file paths in one signing command (Windows takes 32767 in all).
SIGN_BATCH_CHARS = 20000


class BuildError(Exception):
    pass


def say(message: str) -> None:
    print(f"build_engine_windows: {message}", file=sys.stderr, flush=True)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _open_url(url: str):
    """One of the pinned https URLs (ARCHES', the psmux lock's, the crates')."""
    return urllib.request.urlopen(url, timeout=DOWNLOAD_PATIENCE)


def fetch(download: Download, into: Path, open_url: Callable = _open_url) -> Path:
    """The download's file in `into`, fetched once and kept: one there whose
    sha256 isn't the pinned one is fetched again, and a fetched one that isn't
    is refused (and not kept)."""
    file = into / download.file
    if file.is_file() and sha256_of(file) == download.sha256:
        return file
    into.mkdir(parents=True, exist_ok=True)
    part = file.with_name(file.name + ".part")
    say(f"downloading {download.url}")
    try:
        with open_url(download.url) as response, part.open("wb") as out:
            shutil.copyfileobj(response, out)
        got = sha256_of(part)
        if got != download.sha256:
            raise BuildError(f"{download.file}: its sha256 is {got}, not the pinned {download.sha256}")
        os.replace(part, file)
    finally:
        part.unlink(missing_ok=True)
    return file


def lock_crates(lock_text: str) -> list[Download]:
    """The crates.io crates a Cargo.lock names, each as the download of its
    published crate with the lock's checksum. The workspace's own crates have
    no source and are left out; any other source can't be fetched from here."""
    crates = []
    for package in tomllib.loads(lock_text).get("package", []):
        name, version, source = package["name"], package["version"], package.get("source")
        if source is None:
            continue
        if source != CRATES_REGISTRY or not package.get("checksum"):
            raise BuildError(f"{name} {version}: its source {source!r} is not crates.io with a checksum")
        crates.append(Download(name, version, CRATE_URL.format(name=name, version=version), package["checksum"]))
    return crates


def parse_spdx(expression: str):
    """An SPDX license expression as ("id", license, exception | None),
    ("or", [nodes]) or ("and", [nodes]). The old "MIT/Apache-2.0" crates.io
    spelling means OR."""
    tokens = re.findall(r"[()]|[^\s()]+", expression.replace("/", " OR "))
    at = 0

    def peek() -> str | None:
        return tokens[at] if at < len(tokens) else None

    def take() -> str:
        nonlocal at
        if at >= len(tokens):
            raise BuildError(f"the license expression {expression!r} ends too soon")
        at += 1
        return tokens[at - 1]

    def chain(word: str, operand: Callable):
        nodes = [operand()]
        while peek() == word:
            take()
            nodes.append(operand())
        return nodes[0] if len(nodes) == 1 else (word.lower(), nodes)

    def either():
        return chain("OR", lambda: chain("AND", atom))

    def atom():
        token = take()
        if token == "(":
            node = either()
            if take() != ")":
                raise BuildError(f"the license expression {expression!r} has an unclosed parenthesis")
            return node
        if token in (")", "AND", "OR", "WITH"):
            raise BuildError(f"the license expression {expression!r} has a stray {token!r}")
        exception = None
        if peek() == "WITH":
            take()
            exception = take()
        return ("id", token, exception)

    node = either()
    if at != len(tokens):
        raise BuildError(f"the license expression {expression!r} has a stray {tokens[at]!r}")
    return node


def spdx_allowed(node) -> bool:
    """Whether the licenses the expression leaves a user to choose from include
    an allowlisted way of using the crate."""
    kind = node[0]
    if kind == "id":
        return node[1] in ALLOWED_LICENSES and (node[2] is None or node[2] in ALLOWED_EXCEPTIONS)
    return (any if kind == "or" else all)(spdx_allowed(n) for n in node[1])


def standard_text(license_id: str) -> str | None:
    file = STANDARD_TEXTS / f"{license_id}.txt"
    return file.read_text(encoding="utf-8").strip() if file.is_file() else None


def standard_license_ids(node) -> list[str] | None:
    """The licenses of the first way through the expression whose every license
    has a standard text here (and no exception to it), or None."""
    kind = node[0]
    if kind == "id":
        return [node[1]] if node[2] is None and node[1] in ALLOWED_LICENSES and standard_text(node[1]) else None
    if kind == "or":
        return next((ids for ids in map(standard_license_ids, node[1]) if ids), None)
    parts = [standard_license_ids(n) for n in node[1]]
    return None if any(p is None for p in parts) else [i for p in parts for i in p]


def crate_license_texts(crate: Download, archive: Path) -> list[tuple[str, str]]:
    """The license texts to ship for a published crate: (file name, text) of
    each license file at the root of the crate, else (if it says its license
    is an allowlisted one) the standard text of it, headed with the crate and
    its authors. A BuildError names a crate whose license isn't allowlisted."""
    top = f"{crate.name}-{crate.version}/"
    with tarfile.open(archive, "r:gz") as tar:
        members = {m.name: m for m in tar.getmembers() if m.isfile() and m.name.startswith(top)}
        manifest = members.get(top + "Cargo.toml")
        if manifest is None:
            raise BuildError(f"{crate.name} {crate.version}: the published crate has no Cargo.toml")
        package = tomllib.loads(tar.extractfile(manifest).read().decode("utf-8")).get("package", {})
        expression = package.get("license")
        who = f"{crate.name} {crate.version}"
        if not isinstance(expression, str) or not expression.strip():
            raise BuildError(f"{who}: states no SPDX license (so none can be checked against the allowlist)")
        node = parse_spdx(expression)
        if not spdx_allowed(node):
            raise BuildError(f"{who}: license {expression!r} is not on the allowlist of permissive licenses")
        wanted = {package["license-file"]} if isinstance(package.get("license-file"), str) else set()
        files = sorted(rel for rel in (n[len(top):] for n in members)
                       if "/" not in rel and (rel in wanted or CRATE_LICENSE_FILE.match(rel)))
        texts = [(rel, tar.extractfile(members[top + rel]).read().decode("utf-8", errors="replace").strip())
                 for rel in files]
    texts = [(rel, text) for rel, text in texts if text]
    if texts:
        return texts
    ids = standard_license_ids(node)
    if ids is None:
        raise BuildError(f"{who}: ships no license file and there is no standard text here for {expression!r}")
    authors = ", ".join(a for a in package.get("authors", []) if isinstance(a, str)) or f"the authors of {crate.name}"
    head = (f"{who} (crates.io), by {authors}, is licensed under {expression}.\n"
            "The published crate ships no license file; this is the standard text of ")
    return [(f"standard-{i}", f"{head}{i}.\n\n" + (standard_text(i) or "").replace(COPYRIGHT_MARK,
                                                                                f"Copyright (c) {authors}"))
            for i in ids]


def _notice_file(dest: Path, crate: str, version: str, rel: str) -> Path:
    stem = re.sub(r"[^A-Za-z0-9._-]", "_", f"rust-{crate}-{version}-{rel.removesuffix('.txt')}")
    return dest / f"{stem}.txt"


def write_crate_licenses(lock_text: str, dest: Path, cache: Path, open_url: Callable = _open_url) -> int:
    """For each registry crate of `lock_text`, its published crate fetched
    (checked against the lock's checksum, kept in `cache`) and its license texts
    written into `dest`, one file each, for the app's notices. Every crate is
    looked at before the build fails, so the error names all of the ones
    whose license isn't allowed. How many files it wrote."""
    crates = lock_crates(lock_text)
    with ThreadPoolExecutor(CRATE_FETCHES) as pool:
        archives = list(pool.map(lambda c: fetch(c, cache, open_url), crates))
    dest.mkdir(parents=True, exist_ok=True)
    written, refused = 0, []
    for crate, archive in zip(crates, archives):
        try:
            for rel, text in crate_license_texts(crate, archive):
                _notice_file(dest, crate.name, crate.version, rel).write_text(text + "\n", encoding="utf-8")
                written += 1
        except BuildError as e:
            refused.append(str(e))
    if refused:
        raise BuildError("the crates' licenses can't be shipped: " + "; ".join(refused))
    return written


def add_psmux_crate_licenses(dest: Path, downloads: Path, open_url: Callable = _open_url) -> int:
    """Into `dest` (the engine's licenses folder): the license texts of every
    crate psmux.exe links (its Cargo.lock's crates.io crates and its two vendored
    forks). How many files."""
    lock = fetch(PSMUX_LOCK, downloads / "psmux-lock", open_url).read_text(encoding="utf-8")
    count = write_crate_licenses(lock, dest, downloads / "crates", open_url)
    for vendored in PSMUX_VENDORED:
        file = fetch(vendored, downloads / "psmux-vendored" / vendored.name, open_url)
        _notice_file(dest, vendored.name, vendored.version, file.name).write_bytes(file.read_bytes())
        count += 1
    return count


def merge(base: dict, patch: dict) -> dict:
    """`patch` merged into `base` as Tauri merges a platform config over its
    own (JSON Merge Patch, RFC 7396): objects key by key, anything else
    replaced, a null removing the key."""
    merged = dict(base)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def check_sign_command(command: object) -> dict:
    """A Tauri custom signCommand as the release job writes one: {cmd, args},
    one of its args "%1" (the file)."""
    if not (isinstance(command, dict) and isinstance(command.get("cmd"), str) and command["cmd"]
            and isinstance(command.get("args"), list) and all(isinstance(a, str) for a in command["args"])
            and any("%1" in a for a in command["args"])):
        raise BuildError('a signCommand is {"cmd": "<program>", "args": [..., "%1"]}')
    return command


def write_sign_config(conf: Path, command: object) -> None:
    """Merge `command` into `conf` as bundle.windows.signCommand, keeping the
    rest of it (the engine's beforeBuildCommand and resources). Replaced in
    one step, never left half written."""
    data = json.loads(conf.read_text(encoding="utf-8")) if conf.exists() else {}
    data = merge(data, {"bundle": {"windows": {"signCommand": check_sign_command(command)}}})
    fd, tmp = tempfile.mkstemp(prefix=conf.name, suffix=".tmp", dir=conf.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, conf)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def sign_command_in(conf: Path) -> dict | None:
    """The signCommand `conf` has, if any."""
    if not conf.exists():
        return None
    command = json.loads(conf.read_text(encoding="utf-8")).get("bundle", {}).get("windows", {}).get("signCommand")
    return None if command is None else check_sign_command(command)


def sign_argvs(command: dict, files: list[Path]) -> list[list[str]]:
    """The commands that sign `files` with `command`: its "%1" argument
    replaced by as many files as fit in one command line (signtool signs
    them all); where "%1" is inside a longer argument, one file each."""
    cmd, args = command["cmd"], command["args"]
    if "%1" not in args:
        return [[cmd, *(a.replace("%1", str(f)) for a in args)] for f in files]
    at = args.index("%1")
    batches: list[list[str]] = []
    for f in map(str, files):
        if batches and sum(len(p) + 1 for p in batches[-1]) + len(f) <= SIGN_BATCH_CHARS:
            batches[-1].append(f)
        else:
            batches.append([f])
    return [[cmd, *args[:at], *batch, *args[at + 1:]] for batch in batches]


def signed_files(root: Path) -> list[Path]:
    """The engine's PE executables, libraries and extension modules."""
    files = []
    for path in root.rglob("*"):
        if path.suffix.lower() in SIGNED_SUFFIXES and path.is_file():
            try:
                pe_machine(path)
            except BuildError:
                continue
            files.append(path)
    return sorted(files)


def signature_status(files: list[Path]) -> dict[Path, str]:
    """Each file's Authenticode status, as Windows judges it ("Valid", "NotSigned", ...)."""
    if not files:
        return {}
    listing = WORK / "signature-check.txt"
    listing.write_text("\n".join(map(str, files)) + "\n", encoding="utf-8")
    quoted = str(listing).replace("'", "''")
    script = (f"Get-Content -LiteralPath '{quoted}' -Encoding UTF8 | Where-Object {{ $_ }} | ForEach-Object "
              "{ '{0}|{1}' -f (Get-AuthenticodeSignature -LiteralPath $_).Status, $_ }")
    out = run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script], capture=True)
    status = {}
    for line in out.splitlines():
        state, sep, path = line.strip().partition("|")
        if sep:
            status[Path(path)] = state
    return {f: status.get(f, "Unknown") for f in files}


def _certificate_table_entry(data: bytes) -> int | None:
    """Where a PE file's header keeps its certificate table entry (file offset
    and size of the Authenticode signature), or None when it has none."""
    if len(data) < 64 or data[:2] != b"MZ":
        return None
    pe = int.from_bytes(data[60:64], "little")
    optional = pe + 24
    if data[pe:pe + 4] != b"PE\0\0" or len(data) < optional + 2:
        return None
    magic = int.from_bytes(data[optional:optional + 2], "little")
    if magic not in (0x10B, 0x20B):
        return None
    count_at = optional + (108 if magic == 0x20B else 92)
    entry = count_at + 4 + 8 * 4    # IMAGE_DIRECTORY_ENTRY_SECURITY is the fifth
    if len(data) < entry + 8 or int.from_bytes(data[count_at:count_at + 4], "little") < 5:
        return None
    return entry


def clear_dangling_certificate_table(path: Path) -> bool:
    """Empty `path`'s certificate table entry when the table it names is not in
    the file. python-build-standalone's stripped zlib1.dll is one: stripping cut
    the signature off the end and left the header pointing at it, and signtool
    refuses such a file (0x800700C1, "bad exe format") instead of signing it.
    A table that lies within the file is a signature and is never touched.
    Whether it changed the file."""
    data = path.read_bytes()
    entry = _certificate_table_entry(data)
    if entry is None:
        return False
    offset = int.from_bytes(data[entry:entry + 4], "little")
    size = int.from_bytes(data[entry + 4:entry + 8], "little")
    if not (offset or size) or (size and offset + size <= len(data)):
        return False
    fd, tmp = tempfile.mkstemp(prefix=path.name, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data[:entry] + bytes(8) + data[entry + 8:])
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return True


def sign_engine(root: Path, command: dict,
                status_of: Callable[[list[Path]], dict[Path, str]] = signature_status,
                execute: Callable[[list[str]], object] = lambda argv: run(argv)) -> int:
    """Sign every PE file of the engine at `root` that has no valid signature
    with `command`, then require all of them to verify. How many it signed."""
    files = signed_files(root)
    unsigned = [f for f, state in status_of(files).items() if state != "Valid"]
    for f in unsigned:
        if clear_dangling_certificate_table(f):
            print(f"build_engine_windows: {f.relative_to(root)} named a signature it no longer carries; cleared")
    for argv in sign_argvs(command, unsigned):
        execute(argv)
    bad = [f"{f.relative_to(root)} ({state})" for f, state in status_of(files).items() if state != "Valid"]
    if bad:
        raise BuildError("not validly signed after signing: " + ", ".join(bad))
    return len(unsigned)


def verify_engine_signatures(root: Path, signtool: str) -> int:
    files = signed_files(root)
    if not files:
        raise BuildError(f"no PE files to verify in {root}")
    for path in files:
        try:
            run([signtool, "verify", "/pa", "/q", str(path)], capture=True)
        except BuildError as exc:
            raise BuildError(f"{path} failed Authenticode verification: {exc}") from exc
    return len(files)


def missing_parts(engine: Path) -> list[str]:
    """What a complete engine has that `engine` doesn't."""
    return [part for part in PARTS if not (engine / part).is_file()]


def prune(stage: Path) -> None:
    for rel in PRUNE:
        path = stage / rel
        if path.is_dir():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    for pattern in PRUNE_GLOBS:
        for path in stage.glob(pattern):
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()


def build_id(stamp: str) -> str:
    return hashlib.sha256(stamp.encode()).hexdigest()[:16]


# The file beside the build folders naming the app's own (native_engine::bundled_engine_at).
POINTER = "BUILD"
BUILD_NAME = re.compile(r"[0-9a-f]{1,64}")


def built_engine(out: Path) -> Path | None:
    """The build folder `out`'s pointer names, if it names one that is there."""
    try:
        tag = (out / POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return out / tag if BUILD_NAME.fullmatch(tag) and (out / tag).is_dir() else None


def place_build(stage: Path, out: Path, tag: str) -> Path:
    """Make the engine staged in `stage` the one in `out`: moved to out/<tag>,
    which the pointer out/BUILD then names (replaced in one step), and nothing
    else left in `out`, so the bundle carries this build alone. Every path it
    installs is in its own build's folder but the pointer: an update never
    writes over a file of the build still running. Returns out/<tag>."""
    if not BUILD_NAME.fullmatch(tag):
        raise BuildError(f"{tag!r} is no build id")
    out.mkdir(parents=True, exist_ok=True)
    engine = out / tag
    shutil.rmtree(engine, ignore_errors=True)
    shutil.move(str(stage), str(engine))
    fd, tmp = tempfile.mkstemp(prefix=POINTER, suffix=".tmp", dir=out)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(tag + "\n")
        os.replace(tmp, out / POINTER)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    for path in out.iterdir():
        if path.name in (tag, POINTER):
            continue
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink()
    return engine


def arch_for(target: str | None) -> Arch:
    """The pins of the app's architecture: `target` (a Rust target triple), or
    x86_64 when it is empty."""
    arch = ARCHES.get(target or X86_64)
    if arch is None:
        raise BuildError(f"unsupported target {target} (only {', '.join(ARCHES)})")
    return arch


def pe_machine(path: Path) -> str:
    """The machine a Windows executable or DLL is for, as PE_MACHINES names it."""
    invalid = BuildError(f"{path.name} is not a Windows executable")
    with path.open("rb") as f:
        size = os.fstat(f.fileno()).st_size
        head = f.read(64)
        if len(head) < 64 or head[:2] != b"MZ":
            raise invalid
        offset, = struct.unpack_from("<I", head, 60)
        if offset < len(head):
            raise invalid
        f.seek(offset)
        pe = f.read(24)  # PE signature and COFF header.
        if len(pe) != 24 or pe[:4] != b"PE\0\0":
            raise invalid
        code, sections, _, _, _, optional_size, flags = struct.unpack_from("<HHIIIHH", pe, 4)
        if not sections or not flags & 0x0002:  # IMAGE_FILE_EXECUTABLE_IMAGE
            raise invalid
        optional = f.read(optional_size)
        if len(optional) != optional_size or optional_size < 2:
            raise invalid
        magic, = struct.unpack_from("<H", optional)
        directory_start = {0x10B: 96, 0x20B: 112}.get(magic)  # PE32 and PE32+
        if directory_start is None or optional_size < directory_start:
            raise invalid
        directories, = struct.unpack_from("<I", optional, directory_start - 4)
        section_table_end = f.tell() + sections * 40
        if directory_start + directories * 8 > optional_size or section_table_end > size:
            raise invalid
        for _ in range(sections):
            raw_size, raw_offset = struct.unpack_from("<II", f.read(40), 16)
            if raw_size and (raw_offset < section_table_end or raw_offset + raw_size > size):
                raise invalid
    return PE_MACHINES.get(code, f"0x{code:04x}")


def check_machine(path: Path, want: str) -> None:
    got = pe_machine(path)
    if got != want:
        raise BuildError(f"{path.name} is built for {got}, not {want}")


def stamp_for(engine_tree: str, sign: dict | None, arch: Arch, variant: str = "") -> str:
    """The build's inputs: a build with the same ones does nothing. `variant`
    (BRINDLE_BUILD_VARIANT) gives the same inputs another BUILD id: the
    release job's "previous" build (scripts/windows/release_update_check.py)."""
    signer = hashlib.sha256(json.dumps(sign, sort_keys=True).encode()).hexdigest()[:16] if sign else "none"
    script = sha256_of(Path(__file__))[:16]
    return (f"python={arch.python.file} psmux={arch.psmux.file} target={arch.target} brindle={engine_tree} "
            f"sign={signer} build={script}" + (f" variant={variant}" if variant else ""))


def run(argv: list[str], cwd: Path | None = None, env: dict | None = None, capture: bool = False) -> str:
    done = subprocess.run(argv, cwd=cwd, env=env, text=True, capture_output=capture, check=False)
    if done.returncode != 0:
        detail = f": {(done.stderr or done.stdout or '').strip()[-2000:]}" if capture else ""
        raise BuildError(f"{Path(argv[0]).name} {' '.join(argv[1:3])} ... exited {done.returncode}{detail}")
    return done.stdout or ""


def extract_tar(archive: Path, into: Path) -> None:
    with tarfile.open(archive) as tar:
        tar.extractall(into, filter="data")


def clean_env(home: Path) -> dict:
    """Windows' own environment and nothing of this machine's: what the engine
    must run with."""
    system_root = os.environ.get("SYSTEMROOT", r"C:\Windows")
    return {"SYSTEMROOT": system_root, "PATH": str(Path(system_root) / "System32"), "USERPROFILE": str(home),
            "TEMP": str(home), "TMP": str(home), "LOCALAPPDATA": str(home), "APPDATA": str(home)}


def check_runs(engine: Path, build: str, want: str) -> None:
    """The engine's brindle prints its version, and its psmux runs, from
    outside the engine with a clean environment."""
    home = WORK / "home"
    home.mkdir(parents=True, exist_ok=True)
    python = engine / "python" / "python.exe"
    got = run([str(python), "-I", "-B", "-X", f"brindle-build={build}", "-m", "brindle", "--version"],
              cwd=home, env=clean_env(home), capture=True).strip().splitlines()
    if not got or got[-1].strip() != f"brindle {want}":
        raise BuildError(f"{python} -m brindle --version printed {got!r}, wanted 'brindle {want}'")
    run([str(engine / "bin" / "psmux.exe"), "-V"], cwd=home, env=clean_env(home), capture=True)


def build(force: bool, target: str | None = None) -> None:
    if sys.platform != "win32":
        raise BuildError("builds the Windows engine; run it on Windows")
    arch = arch_for(target or os.environ.get("TAURI_ENV_TARGET_TRIPLE"))
    uv = shutil.which("uv")
    if not uv:
        raise BuildError("needs uv (https://docs.astral.sh/uv) to build brindle's wheel")
    src = Path(os.environ.get("BRINDLE_SRC") or run(["git", "-C", str(APP), "rev-parse", "--show-toplevel"],
                                                   capture=True).strip())
    ref = os.environ.get("BRINDLE_REF", "HEAD")
    commit = run(["git", "-C", str(src), "rev-parse", "--verify", f"{ref}^{{commit}}"], capture=True).strip()
    listing = run(["git", "-C", str(src), "ls-tree", commit, "--", *ENGINE_PATHS], capture=True)
    engine_tree = hashlib.sha256(listing.encode()).hexdigest()[:16]
    sign = sign_command_in(CONF)
    stamp = stamp_for(engine_tree, sign, arch, os.environ.get("BRINDLE_BUILD_VARIANT", ""))
    current = built_engine(OUT)
    stamp_file = current / ".stamp" if current else None
    if not force and stamp_file and stamp_file.is_file() and stamp_file.read_text(encoding="utf-8") == stamp:
        say(f"{current} is up to date (brindle {commit[:10]}, {arch.target})")
        return

    downloads = WORK / "downloads"
    python_archive = fetch(arch.python, downloads)
    psmux_zip = fetch(arch.psmux, downloads)

    stage = WORK / "stage"
    shutil.rmtree(stage, ignore_errors=True)
    stage.mkdir(parents=True)
    extract_tar(python_archive, stage)
    python = stage / "python" / "python.exe"
    (stage / "bin").mkdir()
    (stage / "licenses").mkdir()
    with zipfile.ZipFile(psmux_zip) as z:
        (stage / "bin" / "psmux.exe").write_bytes(z.read("psmux.exe"))
        (stage / "licenses" / "psmux.txt").write_bytes(z.read("LICENSE"))
    # Each program of the machine its pin says (an x86_64 Python in the ARM64 engine, for now).
    check_machine(python, arch.python.machine)
    check_machine(stage / "bin" / "psmux.exe", arch.psmux.machine)
    shutil.copyfile(stage / "python" / "LICENSE.txt", stage / "licenses" / "python.txt")
    say("fetching the license texts of the crates psmux.exe links")
    say(f"{add_psmux_crate_licenses(stage / 'licenses', downloads)} crate license files")

    # brindle's dependencies as its uv.lock pins them (with their hashes), then brindle.
    brindle_src, wheel = WORK / "brindle-src", WORK / "wheel"
    for d in (brindle_src, wheel):
        shutil.rmtree(d, ignore_errors=True)
    brindle_src.mkdir()
    archive = WORK / "brindle-src.tar"
    run(["git", "-C", str(src), "archive", "--format=tar", "-o", str(archive), commit, "--", *ENGINE_PATHS])
    extract_tar(archive, brindle_src)
    run([uv, "build", "--quiet", "--wheel", "--out-dir", str(wheel), str(brindle_src)])
    requirements = WORK / "requirements.txt"
    run([uv, "export", "--quiet", "--project", str(brindle_src), "--frozen", "--no-dev", "--no-emit-project",
         "--no-header", "-o", str(requirements)])
    run([uv, "pip", "install", "--quiet", "--python", str(python), "--break-system-packages", "-r", str(requirements)])
    wheels = sorted(wheel.glob("brindle-*.whl"))
    if len(wheels) != 1:
        raise BuildError(f"uv build left {len(wheels)} brindle wheels in {wheel}")
    run([uv, "pip", "install", "--quiet", "--python", str(python), "--break-system-packages", "--no-deps",
         str(wheels[0])])
    want = run([str(python), "-I", "-c", "import importlib.metadata as m; print(m.version('brindle'))"],
               capture=True).strip()

    prune(stage)
    # All the bytecode, now: the app runs python -B. unchecked-hash: valid
    # whatever mtimes the install gives the sources.
    for cache in list((stage / "python" / "Lib").rglob("__pycache__")):
        shutil.rmtree(cache)
    run([str(python), "-I", "-m", "compileall", "-q", "-j0", "--invalidation-mode", "unchecked-hash",
         str(stage / "python" / "Lib")], capture=True)

    if sign:
        say(f"signed {sign_engine(stage, sign)} of the engine's executables and libraries")
    tag = build_id(stamp)
    (stage / "BUILD").write_text(tag + "\n", encoding="utf-8")
    missing = missing_parts(stage)
    if missing:
        raise BuildError("the staged engine has no " + ", ".join(missing))
    check_runs(stage, tag, want)

    engine = place_build(stage, OUT, tag)
    # Again where it is bundled from: nothing in it may name the staging directory.
    check_runs(engine, tag, want)
    (engine / ".stamp").write_text(stamp, encoding="utf-8")
    size = sum(p.stat().st_size for p in engine.rglob("*") if p.is_file()) >> 20
    say(f"{engine}: brindle {want} ({commit[:10]}), {arch.target}, Python {PY_VERSION} ({arch.python.machine}), "
        f"psmux {PSMUX_VERSION} ({arch.psmux.machine}), {size} MiB, BUILD {tag}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", nargs="?", choices=["build", "sign-config", "check-arch", "verify-engine"],
                        default="build")
    parser.add_argument("files", nargs="*", type=Path, help="executables for check-arch or the root for verify-engine")
    parser.add_argument("--signtool", help="SignTool executable for verify-engine")
    parser.add_argument("--force", action="store_true", help="rebuild even when the engine is up to date")
    parser.add_argument("--target", help="the app's Rust target triple (default: TAURI_ENV_TARGET_TRIPLE, else x86_64)")
    parser.add_argument("--conf", type=Path, default=CONF, help=argparse.SUPPRESS)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "sign-config":
            write_sign_config(args.conf, json.loads(sys.stdin.read()))
        elif args.command == "verify-engine":
            if len(args.files) != 1 or not args.signtool:
                raise BuildError("verify-engine requires an engine directory and --signtool")
            count = verify_engine_signatures(args.files[0], args.signtool)
            print(f"The engine's {count} executables and libraries verify.")
        elif args.command == "check-arch":
            machine = arch_for(args.target).target.split("-", 1)[0]
            if not args.files:
                raise BuildError("check-arch: no files to check")
            for file in args.files:
                check_machine(file, machine)
                say(f"{file}: {machine}")
        else:
            build(args.force, args.target)
    except (BuildError, json.JSONDecodeError) as e:
        say(str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
