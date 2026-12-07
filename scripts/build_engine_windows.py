#!/usr/bin/env python3
r"""build_engine_windows.py: build the engine the Windows app carries, into
app/src-tauri/engine/ (installed beside brindle.exe as engine\, see
tauri.windows.conf.json, which runs this before every Windows `tauri build`),
as app/scripts/build_engine.sh builds the Mac app's:

  python\         python-build-standalone's CPython 3.12 (x86_64,
                  install_only_stripped), with brindle and its uv.lock-pinned
                  dependencies installed into its Lib\site-packages
  bin\psmux.exe   psmux, which runs the agents' panes on Windows (tmux's place),
                  from its GitHub release zip
  BUILD           this build's id (its inputs' hash): the app runs the engine
                  as python\python.exe -I -B -X brindle-build=<BUILD> -m brindle
                  (native_engine::start_command), so it knows a daemon of this
                  build from an older one's
  licenses\       Python's and psmux's licenses, for the app's third-party
                  notices (app/scripts/notices.mjs); the Python packages keep
                  theirs in their *.dist-info

The app takes the engine for its own when engine\python\python.exe is there
(native_engine::bundled_engine_at), puts engine\bin first on the daemon's PATH
(so the engine finds this psmux), and never offers the first run's install.

brindle comes from this same checkout (BRINDLE_SRC, default the repo's root) at
BRINDLE_REF (default HEAD, so uncommitted engine changes aren't in it): only the
engine's own paths, exported with `git archive`. The build is keyed on those
paths' trees, not the commit. Downloads are pinned by sha256 (a download that
doesn't match is refused) and cached, in app/src-tauri/target/engine-build/. A
second run with the same inputs does nothing (engine\.stamp); --force rebuilds.

Signing: Tauri signs the app's exe and its installer, not the resources. When
tauri.windows.conf.json has a bundle.windows.signCommand (the release job's
signing setup merges one in with `sign-config`), every .exe, .dll and .pyd of
the engine without a valid Authenticode signature is signed with that same
command, and each must then verify, or the build fails.

Usage:
  python scripts/build_engine_windows.py [--force]
  python scripts/build_engine_windows.py sign-config < sign-command.json
      merges {"bundle": {"windows": {"signCommand": <stdin's JSON>}}} into
      tauri.windows.conf.json, keeping what is there
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
OUT = APP / "src-tauri" / "engine"
CONF = APP / "src-tauri" / "tauri.windows.conf.json"
# This checkout's own, as build_engine.sh's: the build deletes and recreates its staging here.
WORK = APP / "src-tauri" / "target" / "engine-build"
TARGET = "x86_64-pc-windows-msvc"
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

    @property
    def file(self) -> str:
        return self.url.rsplit("/", 1)[-1]


PY_VERSION = "3.12.15"
PY_RELEASE = "20261003"
PYTHON = Download(
    "python", f"{PY_VERSION}+{PY_RELEASE}",
    "https://github.com/astral-sh/python-build-standalone/releases/download/"
    f"{PY_RELEASE}/cpython-{PY_VERSION}+{PY_RELEASE}-{TARGET}-install_only_stripped.tar.gz",
    "6fba7f2ae506facf41d457ea8293c7497910a675c69a4e954875169410a50402",
)
PSMUX_VERSION = "3.4.0"
PSMUX = Download(
    "psmux", PSMUX_VERSION,
    f"https://github.com/psmux/psmux/releases/download/v{PSMUX_VERSION}/psmux-v{PSMUX_VERSION}-windows-x64.zip",
    "a66b6be7c13c6fa0dc3660a267b9e34eaa91a4eb7f07fbd55a0468018bd0f721",
)
DOWNLOADS = (PYTHON, PSMUX)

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
)
PRUNE_GLOBS = ("python/DLLs/_test*.pyd", "python/DLLs/_ctypes_test.pyd", "python/Lib/site-packages/pip*")
# The files Authenticode signs.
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
    """One of DOWNLOADS' pinned https URLs."""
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
    """The engine's files Authenticode signs."""
    return sorted(p for p in root.rglob("*") if p.is_file() and p.suffix.lower() in SIGNED_SUFFIXES)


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


def sign_engine(root: Path, command: dict,
                status_of: Callable[[list[Path]], dict[Path, str]] = signature_status,
                execute: Callable[[list[str]], object] = lambda argv: run(argv)) -> int:
    """Sign every file of the engine at `root` that has no valid signature
    with `command`, then require all of them to verify. How many it signed."""
    files = signed_files(root)
    unsigned = [f for f, state in status_of(files).items() if state != "Valid"]
    for argv in sign_argvs(command, unsigned):
        execute(argv)
    bad = [f"{f.relative_to(root)} ({state})" for f, state in status_of(files).items() if state != "Valid"]
    if bad:
        raise BuildError("not validly signed after signing: " + ", ".join(bad))
    return len(unsigned)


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


def stamp_for(engine_tree: str, sign: dict | None) -> str:
    """The build's inputs: a build with the same ones does nothing."""
    signer = hashlib.sha256(json.dumps(sign, sort_keys=True).encode()).hexdigest()[:16] if sign else "none"
    script = sha256_of(Path(__file__))[:16]
    return (f"python={PYTHON.version} psmux={PSMUX.version} target={TARGET} brindle={engine_tree} "
            f"sign={signer} build={script}")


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


def build(force: bool) -> None:
    if sys.platform != "win32":
        raise BuildError("builds the Windows engine; run it on Windows")
    target = os.environ.get("TAURI_ENV_TARGET_TRIPLE", "")
    if target not in ("", TARGET):
        raise BuildError(f"unsupported target {target} (only {TARGET})")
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
    stamp = stamp_for(engine_tree, sign)
    stamp_file = OUT / ".stamp"
    if not force and stamp_file.is_file() and stamp_file.read_text(encoding="utf-8") == stamp:
        say(f"{OUT} is up to date (brindle {commit[:10]})")
        return

    downloads = WORK / "downloads"
    python_archive = fetch(PYTHON, downloads)
    psmux_zip = fetch(PSMUX, downloads)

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
    shutil.copyfile(stage / "python" / "LICENSE.txt", stage / "licenses" / "python.txt")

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

    shutil.rmtree(OUT, ignore_errors=True)
    shutil.move(str(stage), str(OUT))
    # Again where it is bundled from: nothing in it may name the staging directory.
    check_runs(OUT, tag, want)
    stamp_file.write_text(stamp, encoding="utf-8")
    size = sum(p.stat().st_size for p in OUT.rglob("*") if p.is_file()) >> 20
    say(f"{OUT}: brindle {want} ({commit[:10]}), Python {PY_VERSION}, psmux {PSMUX_VERSION}, {size} MiB, BUILD {tag}")


def main(argv: Iterable[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", nargs="?", choices=["build", "sign-config"], default="build")
    parser.add_argument("--force", action="store_true", help="rebuild even when the engine is up to date")
    parser.add_argument("--conf", type=Path, default=CONF, help=argparse.SUPPRESS)
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "sign-config":
            write_sign_config(args.conf, json.loads(sys.stdin.read()))
        else:
            build(args.force)
    except (BuildError, json.JSONDecodeError) as e:
        say(str(e))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
