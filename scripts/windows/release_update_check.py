#!/usr/bin/env python3
r"""release_update_check.py: the release job's update check (the `windows` job
of .github/workflows/app-release.yml, "Smoke test an update"), run on each
architecture's runner after the fresh install's smoke test and before
signatures are verified or anything is published.

An app update (Tauri's NSIS installer, run by the updater with /UPDATE) stops
only brindle.exe: the old build's daemon and psmux servers keep running from
engine\<old BUILD>\, and the installer writes the new build beside them,
engine\<new BUILD>\, overwriting only engine\BUILD
(scripts/build_engine_windows.py, app/src-tauri/installer-hooks.nsh). This
checks that on a real install:

1. An older build's installer: the published release's, when the site's
   latest.json names a Windows installer of this architecture for another
   version, run only once its updater signature verifies against the
   production key (as the app's updater requires); else (no Windows release
   yet) one built here, unsigned, from this same commit under another BUILD id
   (BRINDLE_BUILD_VARIANT), with this build's installer kept aside and put
   back byte for byte afterwards.
2. It is installed silently into its own folder, and its daemon (--idle-exit)
   and a psmux session (a private server, -L) are started from its engine,
   with a home of their own (BRINDLE_HOME), so nothing of the job's later
   steps meets them.
3. The plan (plan_update, which needs no Windows): what this installer would
   write, from its contents (7z), against the install. It fails when the new
   build has the old one's BUILD id or would write any file in the old build's
   folder, which the running processes hold.
4. This installer is run over it silently, as the updater runs it (/UPDATE).
   Then: engine\BUILD names the new build and its folder is there; no file of
   the old build's folder changed; every process started from the old build is
   still the same running process; every file the installer carries (the app
   exe, its scripts, the new engine) is installed as it carries it, and the
   updated app takes the new engine for its own (native_engine's ignored
   installed-app test); and once the old daemon is stopped, a
   daemon started afterwards (from the build engine\BUILD names) runs from the
   new build's folder.
5. Everything it started is stopped again, whatever happened.

Only a run of the workflow on a Windows runner proves it; the tests run its
decisions (tests/test_build_engine_windows.py).

Usage (Windows, from the repo's root):
  python scripts/windows/release_update_check.py --setup <new installer> --arch x86_64|aarch64
      --version <this build's version> [--work DIR] [--site URL]
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
APP = ROOT / "app"
ENGINE = APP / "src-tauri" / "engine"
TAURI = APP / "node_modules" / "@tauri-apps" / "cli" / "tauri.js"
CONF = APP / "src-tauri" / "tauri.conf.json"
WINDOWS_CONF = APP / "src-tauri" / "tauri.windows.conf.json"
FEED_ROLLBACK = APP / "scripts" / "feed_rollback.mjs"
CARGO_MANIFEST = APP / "src-tauri" / "Cargo.toml"
FINDS_ITS_ENGINE = "native_engine::tests::native_engine_installed_app_finds_its_bundled_engine"
SITE = "https://getbrindle.io/downloads/desktop"
ARCHES = ("x86_64", "aarch64")
POINTER = "BUILD"
BUILD_NAME = re.compile(r"[0-9a-f]{1,64}")
VARIANT = "previous"
# The update check's own psmux server and session, never the default server.
SOCKET = "brindle-update-check"
SESSION = "update-check"
# How many `brindle daemon status` runs a starting daemon is given (as the uninstaller's smoke test).
STATUS_TRIES = 600
# Seconds a download may go without data.
DOWNLOAD_PATIENCE = 120


def _load(name: str, path: Path):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


# What the uninstaller ends and how it reads Windows' processes: reused, not copied.
unw = _load("uninstall_windows", ROOT / "scripts" / "uninstall_windows.py")


class CheckError(Exception):
    pass


def say(message: str) -> None:
    print(f"release_update_check: {message}", flush=True)


# --- decisions (no Windows needed) ---------------------------------------------------------------

def previous_release(manifest: dict | None, arch: str, version: str,
                     site: str = SITE) -> tuple[str, str] | None:
    """The installer of the published release to update from and its updater
    signature: latest.json's windows-<arch> entry, when it names one on the
    site for a version other than this one ("" when it has no signature, which
    check() refuses). None: there is none, so the job builds the older one itself."""
    if not isinstance(manifest, dict) or manifest.get("version") in (None, version):
        return None
    entry = (manifest.get("platforms") or {}).get(f"windows-{arch}")
    if not isinstance(entry, dict):
        return None
    url, signature = entry.get("url"), entry.get("signature")
    if not isinstance(url, str) or not url.startswith(site.rstrip("/") + "/") or not url.endswith("-setup.exe"):
        return None
    return url, signature if isinstance(signature, str) else ""


def read_pointer(engines: Path) -> str | None:
    """The build engine\\BUILD names, if it is a build id."""
    try:
        tag = (engines / POINTER).read_text(encoding="utf-8").strip()
    except OSError:
        return None
    return tag if BUILD_NAME.fullmatch(tag) else None


def tree(root: Path) -> list[str]:
    """Every file under `root`, as relative paths with forward slashes."""
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def payload(extracted: Path) -> dict[str, Path]:
    """The files an installer writes into its folder (relative path: the
    extracted copy), from its contents as 7z extracts them: $INSTDIR's are the
    folder's, NSIS's own ($PLUGINSDIR...) none."""
    files = {}
    for rel in tree(extracted):
        source = extracted / rel
        if rel.startswith("$INSTDIR/"):
            rel = rel[len("$INSTDIR/"):]
        if not rel.startswith("$"):
            files[rel] = source
    return files


def not_installed(install: Path, extracted: Path) -> list[str]:
    """The installer's files (the app's, its scripts, the new engine's) that
    `install` doesn't hold as the installer carries them: missing or other
    bytes, such as an old app exe a silent install couldn't replace. The
    uninstaller is left out: the installer writes it, it carries none."""
    wrong = []
    for rel, source in sorted(payload(extracted).items()):
        if rel.casefold() == "uninstall.exe":
            continue
        target = install / rel
        if not target.is_file() or target.stat().st_size != source.stat().st_size or _sha256(target) != _sha256(source):
            wrong.append(rel)
    return wrong


def _key(rel: str) -> str:
    return rel.casefold()   # as Windows compares paths


@dataclass
class UpdatePlan:
    old_build: str | None
    new_build: str | None
    overwrites: list[str] = field(default_factory=list)   # the install's files the installer writes again
    in_use: list[str] = field(default_factory=list)       # of those, the old build's (its processes hold them)
    problems: list[str] = field(default_factory=list)


def plan_update(install: Path, extracted: Path) -> UpdatePlan:
    """What running the installer extracted in `extracted` over `install` would
    write, and why it must not run: every file of the old build's folder
    counts as in use (the daemon loads any of them, psmux holds its exe)."""
    old, new = read_pointer(install / "engine"), read_pointer(extracted / "engine")
    if (extracted / "$INSTDIR").is_dir():
        new = new or read_pointer(extracted / "$INSTDIR" / "engine")
    plan = UpdatePlan(old, new)
    if old is None:
        plan.problems.append("the older install has no engine\\BUILD naming its engine")
    if new is None:
        plan.problems.append("the new installer carries no engine\\BUILD naming its engine")
    if plan.problems:
        return plan
    existing = {_key(rel): rel for rel in tree(install)}
    writes = list(payload(extracted))
    plan.overwrites = sorted(existing[_key(rel)] for rel in writes if _key(rel) in existing)
    old_folder = _key(f"engine/{old}/")
    plan.in_use = [rel for rel in plan.overwrites if _key(rel).startswith(old_folder)]
    if new == old:
        plan.problems.append(f"the new build has the old one's BUILD id {old}: it would write into the folder "
                             "the old build's daemon and psmux run from")
    if plan.in_use:
        shown = ", ".join(plan.in_use[:10]) + (f" and {len(plan.in_use) - 10} more" if len(plan.in_use) > 10 else "")
        plan.problems.append(f"the update would overwrite the old build's files in use: {shown}")
    if _key(f"engine/{new}/python/python.exe") not in {_key(rel) for rel in writes}:
        plan.problems.append(f"the new installer has no engine\\{new}\\python\\python.exe")
    return plan


def snapshot(folder: Path) -> dict[str, tuple[int, int, str]]:
    """Each file's size, modification time and sha256."""
    files = {}
    for rel in tree(folder):
        path = folder / rel
        st = path.stat()
        files[rel] = (st.st_size, st.st_mtime_ns, _sha256(path))
    return files


def changed(before: dict, after: dict) -> list[str]:
    """The files of `before` that are gone or different in `after`."""
    return sorted(rel for rel, seen in before.items() if after.get(rel) != seen)


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


# --- on Windows ----------------------------------------------------------------------------------

def run(argv: list, **kw) -> subprocess.CompletedProcess:
    done = subprocess.run([str(a) for a in argv], text=True, check=False, **kw)
    if done.returncode != 0:
        detail = (done.stderr or done.stdout or "").strip()[-2000:] if kw.get("capture_output") else ""
        raise CheckError(f"{Path(str(argv[0])).name} {' '.join(map(str, argv[1:4]))} ... exited {done.returncode}"
                         + (f": {detail}" if detail else ""))
    return done


def fetch_manifest(site: str) -> dict | None:
    """The site's latest.json; None when there is none (404). Any other failure
    fails the check: an unknown answer never passes for "no release"."""
    request = urllib.request.Request(f"{site.rstrip('/')}/latest.json", headers={"User-Agent": "brindle-release-check"})
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_PATIENCE) as response:
            return json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):   # S3 answers 403 for a missing key without list access
            return None
        raise CheckError(f"{site}/latest.json: HTTP {e.code}") from e
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise CheckError(f"{site}/latest.json: {e}") from e


def download(url: str, dest: Path) -> Path:
    request = urllib.request.Request(url, headers={"User-Agent": "brindle-release-check"})
    part = dest.with_name(dest.name + ".part")
    try:
        with urllib.request.urlopen(request, timeout=DOWNLOAD_PATIENCE) as response, part.open("wb") as f:
            shutil.copyfileobj(response, f)
        os.replace(part, dest)
    except (urllib.error.URLError, OSError) as e:
        part.unlink(missing_ok=True)
        raise CheckError(f"{url}: {e}") from e
    return dest


def verify_release(installer: Path, signature: str, work: Path) -> None:
    """Fail unless `signature` (latest.json's, a minisign signature in base64)
    signs `installer` with the production updater key (tauri.conf.json's
    plugins.updater.pubkey), as the app's updater requires before it runs one:
    app/scripts/feed_rollback.mjs's checkSignature, run by Node. Nothing
    downloaded runs in this job (which holds the signing session) unchecked."""
    if not signature.strip():
        raise CheckError("latest.json names no updater signature for the published installer: not running it")
    sig = work / "previous-setup.exe.sig"
    sig.write_text(signature, encoding="utf-8")
    code = ("import { readFileSync } from 'node:fs';"
            f"import {{ checkSignature }} from {json.dumps(FEED_ROLLBACK.as_uri())};"
            "const [conf, sig, file] = process.argv.slice(1);"
            "checkSignature(JSON.parse(readFileSync(conf, 'utf8')).plugins.updater.pubkey,"
            " readFileSync(sig, 'utf8'), readFileSync(file));")
    done = subprocess.run(["node", "--input-type=module", "-e", code, str(CONF), str(sig), str(installer)],
                          capture_output=True, text=True, check=False)
    if done.returncode != 0:
        output = (done.stderr or done.stdout).strip()
        why = next((line.strip() for line in output.splitlines() if line.startswith("Error")), output[-500:])
        raise CheckError(f"the published installer's updater signature doesn't verify: {why}")


def build_previous(setup: Path, work: Path) -> Path:
    """An installer of this commit under another BUILD id, built as the Build
    step builds this one but unsigned (the signCommand is taken out of
    tauri.windows.conf.json for it: nothing of it ships). This build's
    installer (and its updater signature), engine folder and Windows config
    are kept aside and put back afterwards: the later steps verify and
    publish them, and the installer must come back byte for byte."""
    keep = work / "kept"
    shutil.rmtree(keep, ignore_errors=True)
    keep.mkdir(parents=True)
    kept = {f: keep / f.name for f in (setup, setup.with_name(setup.name + ".sig"), WINDOWS_CONF) if f.is_file()}
    for original, copy in kept.items():
        shutil.copy2(original, copy)
    digest = _sha256(setup)
    engine_kept = keep / "engine"
    if ENGINE.exists():
        shutil.move(str(ENGINE), str(engine_kept))
    previous = work / "previous-setup.exe"
    try:
        conf = json.loads(WINDOWS_CONF.read_text(encoding="utf-8"))
        if (conf.get("bundle", {}).get("windows", {})).pop("signCommand", None) is not None:
            WINDOWS_CONF.write_text(json.dumps(conf, indent=2) + "\n", encoding="utf-8")
        say(f"building the older installer from this commit (BRINDLE_BUILD_VARIANT={VARIANT}), unsigned")
        run(["node", TAURI, "build", "--ci", "--bundles", "nsis",
             "--config", json.dumps({"bundle": {"createUpdaterArtifacts": False}})],
            cwd=APP, env=dict(os.environ, BRINDLE_BUILD_VARIANT=VARIANT))
        if not setup.is_file():
            raise CheckError(f"the older build left no {setup}")
        shutil.move(str(setup), str(previous))
    finally:
        shutil.rmtree(ENGINE, ignore_errors=True)
        if engine_kept.exists():
            shutil.move(str(engine_kept), str(ENGINE))
        for original, copy in kept.items():
            shutil.copy2(copy, original)
    if _sha256(setup) != digest:
        raise CheckError(f"{setup} is not the installer this job built after the older build")
    return previous


def install(setup: Path, folder: Path, update: bool = False) -> None:
    """NSIS, silently (/S), into `folder` (/D=, last and unquoted, so no spaces);
    /UPDATE as the updater runs it."""
    if " " in str(folder):
        raise CheckError(f"{folder}: NSIS's /D= takes no folder with spaces")
    run([setup, "/S", *(["/UPDATE"] if update else []), f"/D={folder}"])


def extract(setup: Path, into: Path) -> Path:
    shutil.rmtree(into, ignore_errors=True)
    run(["7z", "x", "-y", f"-o{into}", setup], capture_output=True)
    return into


@dataclass
class Engine:
    folder: Path
    build: str

    @property
    def python(self) -> Path:
        return self.folder / "python" / "python.exe"

    @property
    def psmux(self) -> Path:
        return self.folder / "bin" / "psmux.exe"

    def env(self, home: Path) -> dict:
        """The engine's bin first on PATH (as the app starts it), a home and a psmux server of the check's own."""
        return dict(os.environ, BRINDLE_HOME=str(home / ".brindle"), USERPROFILE=str(home),
                    BRINDLE_NO_ACTIVE_PING="1",
                    BRINDLE_TMUX_SOCKET=SOCKET, PATH=str(self.folder / "bin") + os.pathsep + os.environ.get("PATH", ""))

    def brindle(self, home: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        argv = [self.python, "-I", "-B", "-m", "brindle", *args]
        if check:
            return run(argv, env=self.env(home), cwd=home, capture_output=True)
        return subprocess.run([str(a) for a in argv], env=self.env(home), cwd=home, capture_output=True, text=True)


def engine_of(install: Path) -> Engine:
    build = read_pointer(install / "engine")
    if build is None or not (install / "engine" / build / "python" / "python.exe").is_file():
        raise CheckError(f"{install} has no engine that engine\\BUILD names")
    return Engine(install / "engine" / build, build)


def start_daemon(engine: Engine, home: Path, log: Path) -> int:
    """The daemon, started as the app starts it (-X brindle-build=<BUILD>, --idle-exit),
    left running; returns its pid once `brindle daemon status` answers."""
    flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | getattr(subprocess, "DETACHED_PROCESS", 0)
    with log.open("ab") as out:
        proc = subprocess.Popen([str(engine.python), "-I", "-B", "-X", f"brindle-build={engine.build}", "-m",
                                 "brindle", "daemon", "--idle-exit"], env=engine.env(home), cwd=home,
                                stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT, creationflags=flags)
    for _ in range(STATUS_TRIES):
        if engine.brindle(home, "daemon", "status", check=False).returncode == 0:
            break
        if proc.poll() is not None:
            raise CheckError(f"the daemon of {engine.folder} exited {proc.returncode}:\n{log.read_text(errors='replace')}")
    else:
        raise CheckError(f"the daemon of {engine.folder} didn't start:\n{log.read_text(errors='replace')}")
    info = unw.read_info(home / ".brindle")
    if not info:
        raise CheckError(f"the daemon of {engine.folder} answers but wrote no daemon.json")
    return info["pid"]


def processes_in(system, folder: Path) -> dict[int, tuple[str, int | None]]:
    """Every process whose program is in `folder`: its program and when it began."""
    listed = system.processes()
    if listed is None:
        raise CheckError("Windows' processes can't be listed")
    found = {}
    for pid, image in listed:
        if not unw.within(image, folder):
            continue
        proc = system.open(pid)
        if proc is None:
            continue
        try:
            found[pid] = (image, proc.began())
        finally:
            proc.close()
    return found


def gone_or_changed(system, before: dict[int, tuple[str, int | None]]) -> list[str]:
    """The processes of `before` that are no longer the same running process."""
    lost = []
    for pid, (image, began) in sorted(before.items()):
        proc = system.open(pid)
        try:
            now = (proc.image(), proc.began()) if proc else (None, None)
        finally:
            if proc:
                proc.close()
        if now[1] is None or now != (image, began):
            lost.append(f"{pid} {image}")
    return lost


def check(setup: Path, arch: str, version: str, work: Path, site: str) -> list[str]:
    """The update check; returns what it found wrong (nothing: it passed)."""
    system = unw.WindowsSystem()
    work.mkdir(parents=True, exist_ok=True)
    folder, home = (work / "install").resolve(), (work / "home").resolve()
    for d in (folder, home):
        shutil.rmtree(d, ignore_errors=True)
    home.mkdir(parents=True)

    release = previous_release(fetch_manifest(site), arch, version, site)
    if release:
        url, signature = release
        say(f"updating from the published release: {url}")
        previous, source = download(url, work / "previous-setup.exe"), url
        verify_release(previous, signature, work)
    else:
        say(f"no published Windows {arch} release to update from: building one")
        previous, source = build_previous(setup, work), f"this commit, BRINDLE_BUILD_VARIANT={VARIANT}"

    install(previous, folder)
    old = engine_of(folder)
    started: list[Engine] = [old]
    problems: list[str] = []
    try:
        daemon = start_daemon(old, home, work / "daemon-old.log")
        run([old.psmux, "-L", SOCKET, "new-session", "-d", "-s", SESSION], env=old.env(home), cwd=home,
            capture_output=True)
        first = processes_in(system, old.folder)
        before = snapshot(old.folder)
        extracted = extract(setup, work / "payload")
        plan = plan_update(folder, extracted)
        # The ones that lasted from before the snapshot until now: a psmux client the daemon
        # ran meanwhile, which ends on its own, is no process the update must keep.
        running = {pid: seen for pid, seen in processes_in(system, old.folder).items() if first.get(pid) == seen}
        if daemon not in running:
            raise CheckError(f"the old daemon (pid {daemon}) doesn't run from {old.folder}")
        if not any(Path(image).name.casefold() == "psmux.exe" for image, _ in running.values()):
            raise CheckError(f"no psmux server runs from {old.folder}")
        say(f"old build {old.build}: {len(running)} processes running from it (daemon pid {daemon})")
        say(f"plan: {old.build} -> {plan.new_build}, {len(plan.overwrites)} of the install's files written again")
        if plan.problems:
            return plan.problems

        install(setup, folder, update=True)
        if read_pointer(folder / "engine") != plan.new_build:
            problems.append(f"engine\\BUILD names {read_pointer(folder / 'engine')}, not the new build {plan.new_build}")
        new_folder = folder / "engine" / plan.new_build
        if read_pointer(new_folder) != plan.new_build or not (new_folder / "python" / "python.exe").is_file():
            problems.append(f"the new build's folder {new_folder} isn't there whole")
        overwritten = changed(before, snapshot(old.folder))
        if overwritten:
            problems.append("the update changed the old build's files: " + ", ".join(overwritten[:10]))
        lost = gone_or_changed(system, running)
        if lost:
            problems.append("processes started from the old build no longer run: " + "; ".join(lost))
        # The app itself too: every file the installer carries is there as it carries it.
        stale = not_installed(folder, extracted)
        if stale:
            problems.append(f"after the update, {len(stale)} of the installer's files aren't installed as it "
                            "carries them: " + ", ".join(stale[:10]))
        if problems:
            return problems
        # And the updated app takes the new engine for its own (the fresh install's smoke test's check).
        apps = [rel for rel in payload(extracted) if "/" not in rel and rel.casefold().endswith(".exe")
                and not rel.casefold().startswith("uninstall")]
        if len(apps) != 1:
            return [f"the installer carries {len(apps)} app exes ({', '.join(apps)}), not one"]
        found = subprocess.run(["cargo", "test", "--manifest-path", str(CARGO_MANIFEST), "--lib", "--", "--ignored",
                                "--exact", FINDS_ITS_ENGINE], env=dict(os.environ, BRINDLE_INSTALLED_EXE=str(folder / apps[0])),
                               check=False)
        if found.returncode != 0:
            return [f"the updated app doesn't take the new engine {plan.new_build} for its own ({FINDS_ITS_ENGINE})"]

        # As the new app does: the old daemon goes (pausing its sessions), the new build's starts.
        old.brindle(home, "daemon", "stop")
        new = engine_of(folder)
        started.append(new)
        pid = start_daemon(new, home, work / "daemon-new.log")
        proc = system.open(pid)
        try:
            image = proc.image() if proc else None
        finally:
            if proc:
                proc.close()
        if pid == daemon or not unw.within(image, new.folder):
            problems.append(f"the daemon started after the update (pid {pid}) runs {image}, not from {new.folder}")
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary and not problems:
            with open(summary, "a", encoding="utf-8") as f:
                f.write(f"Update check ({arch}): {old.build} (from {source}) -> {new.build}, old build's "
                        f"{len(running)} processes kept running, {len(before)} files untouched.\n")
        return problems
    finally:
        for engine in reversed(started):
            engine.brindle(home, "daemon", "stop", check=False)
        subprocess.run([str(old.psmux), "-L", SOCKET, "kill-server"], env=old.env(home), cwd=home,
                       capture_output=True, check=False)
        left = unw.stop_engine_processes(folder / "engine", system, own=os.getpid())
        if left:
            say(f"ended what was still running from the update check's install: {left}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--setup", type=Path, required=True, help="this build's NSIS installer")
    parser.add_argument("--arch", choices=ARCHES, required=True)
    parser.add_argument("--version", required=True, help="this build's version")
    parser.add_argument("--work", type=Path, help="scratch folder (default: $RUNNER_TEMP/update-check)")
    parser.add_argument("--site", default=os.environ.get("SITE_DOWNLOADS") or SITE)
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        say("checks a Windows install; run it on Windows")
        return 1
    work = args.work or Path(os.environ.get("RUNNER_TEMP") or ROOT / "app" / "src-tauri" / "target") / "update-check"
    if not args.setup.is_file():
        say(f"no installer {args.setup}")
        return 1
    try:
        problems = check(args.setup.resolve(), args.arch, args.version, work, args.site)
    except CheckError as e:
        problems = [str(e)]
    for problem in problems:
        print(f"::error::{problem}", flush=True)
    if not problems:
        say("the update kept the old build running and installed the new one beside it")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
