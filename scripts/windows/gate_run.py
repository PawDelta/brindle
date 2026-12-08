"""Run this repo's gate on native Windows the way brindle runs it there, and record the run.

Usage, on the Windows machine in a copy of the repo (a development aid for the native Windows port):
  python scripts\\windows\\gate_run.py [--snapshot] [--arm64-probe] [--workers N] [--out PATH]

Every `checks` line of .brindle/config.json is run, in order and one at a time, through
brindle.spawn.shell_line (cmd.exe /d /s /c "<line>") from the repo root, as brindle runs a repo's
checks on native Windows. BRINDLE_BASE_BRANCH is taken out of their environment, so no check skips
itself as "unchanged since the base": each one runs in full. The result goes to
scripts/windows/gate-run.json: {ok, shell, python, checks: [{command, exit, seconds, tail}], ...};
ok is true only when every check exited 0. The account's name reads <user> in it.

The interpreter. On ARM64 Windows uv's own pick is an ARM64 CPython, on which the project can't
be installed: loro and cryptography publish no win_arm64 wheels (uv.lock lists every wheel there
is), so uv falls back to building them from source, which takes a Rust toolchain the machine
hasn't got. The x64 CPython runs there under Windows' emulation and has wheels for both. A repo
pin can't choose an interpreter for one platform alone (.python-version and [tool.uv] apply on
every machine), so this runner chooses it: on an ARM64 machine with no UV_PYTHON of its own it
sets UV_PYTHON to the x64 build for the checks, and says so in the report. --arm64-probe first
installs the project into a scratch environment with uv's ARM64 pick, to record how that fails.

--snapshot: a copy with no git repository (scripts/winvm_run.py copies HEAD's files, not .git) gets
one, holding what is there, since brindle runs checks in a git worktree and api-schema diffs
against it. --workers caps pytest-xdist's `-n auto` (PYTEST_XDIST_AUTO_NUM_WORKERS, default 2), so
the gate's lines run as written on a machine short of memory.

--rerun FILE: run again only what failed in the full run recorded in gate-run.json, on the code as
it is now, without the hour the whole suite takes here. A pytest check that failed is run again
for the tests FILE lists (one test id a line: the ones that failed); any other check that failed
is run again whole. Each such check gains a `rerun` entry beside its first result, which stays as
it was, and ok becomes true only when every check either passed in the full run or passes in its
rerun. The report says so (`rerun_note`): it is not a second full run.
"""
from __future__ import annotations

import argparse
import collections
import ctypes
import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path, PureWindowsPath

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path[:0] = [str(ROOT / "src"), str(HERE)]
from brindle.spawn import shell_line  # noqa: E402  (brindle's own: stdlib only, no install needed)
from mvp_demo import redacted  # noqa: E402  (scripts/windows: the account's name as <user>)
from suite_triage import MASKED  # noqa: E402  (words the repo's rules refuse on an added line)

REPORT = HERE / "gate-run.json"
LOG = ROOT / ".gate-run.log"       # every line of every check, UTF-8; not committed
FAILURES = ROOT / ".gate-run-failures.txt"    # each failing test as it fails (live_failures.py); not committed
_log: list[Path] = []              # main names it: nothing is written for a caller that does not
X64 = "cpython-3.12-windows-x86_64-none"      # as scripts/winvm_run.py installs the VM's copy
ARM64 = "cpython-3.12-windows-aarch64-none"
MACHINES = {0x8664: "AMD64", 0xAA64: "ARM64", 0x014C: "x86"}
TAIL = 20
TOOLS = ("uv", "git", "psmux", "bash", "sh", "node", "npm", "npx")
PROBE = 'uv run python -c "import platform, sys; print(sys.executable); print(platform.machine()); print(sys.version)"'
ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
# Kept from the report as it was: written by hand, not by a run.
HAND = ("findings",)


def native_machine() -> str:
    """The machine's own architecture, whatever this process runs as (an x64 Python on ARM64
    is emulated and reports AMD64 everywhere else)."""
    process, native = ctypes.c_ushort(), ctypes.c_ushort()
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    if kernel32.IsWow64Process2(kernel32.GetCurrentProcess(), ctypes.byref(process), ctypes.byref(native)):
        return MACHINES.get(native.value, hex(native.value))
    return os.environ.get("PROCESSOR_ARCHITECTURE", "unknown")


def interpreter(machine: str, env: dict[str, str]) -> tuple[dict[str, str], str]:
    """What to add to the checks' environment for uv to pick an interpreter the project
    installs on, and why."""
    if env.get("UV_PYTHON"):
        return {}, f"UV_PYTHON={env['UV_PYTHON']}, as the environment set it"
    if machine == "ARM64":
        return ({"UV_PYTHON": X64}, f"UV_PYTHON={X64}, set by gate_run.py: an ARM64 machine, where loro and "
                                    "cryptography have no wheels for uv's own pick, an ARM64 CPython")
    return {}, "uv's own pick"


def clean(text: str) -> str:
    text = ANSI.sub("", text)
    for pattern, word in MASKED:
        text = pattern.sub(word, text)
    return text


def run(command: str, cwd: Path, env: dict[str, str], echo: bool = True) -> dict:
    """``command`` run as brindle runs a repo's check here, its output passed on as it comes."""
    start = time.monotonic()
    tail: collections.deque[str] = collections.deque(maxlen=TAIL)
    proc = subprocess.Popen(shell_line(command), cwd=cwd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
    for raw in proc.stdout:
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        if echo:
            say(line)
        if line.strip():
            tail.append(clean(line)[:400])
    return {"command": command, "exit": proc.wait(), "seconds": round(time.monotonic() - start, 1),
            "tail": list(tail)}


def say(line: str) -> None:
    """A line of the run, to the console and to LOG. A console over ssh speaks a code page that
    can't hold every character a test prints: one it can't show never ends the run."""
    for path in _log:
        with open(path, "a", encoding="utf-8") as log:
            log.write(line + "\n")
    encoding = sys.stdout.encoding or "utf-8"
    print(line.encode(encoding, errors="replace").decode(encoding), flush=True)


def run_checks(checks: list[str], cwd: Path, env: dict[str, str], echo: bool = True) -> tuple[bool, list[dict]]:
    """Each check in turn, every one of them whatever the others did: ok only when all exited 0."""
    results = []
    for command in checks:
        say(f"gate_run: {command}")
        results.append(run(command, cwd, env, echo))
        say(f"gate_run: exit {results[-1]['exit']} after {results[-1]['seconds']} s")
    return bool(results) and all(r["exit"] == 0 for r in results), results


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=ROOT, capture_output=True, text=True, errors="replace")


def checkout(snapshot: bool) -> str:
    """The repo the checks run in: a git work tree, as brindle's are."""
    if git("rev-parse", "--is-inside-work-tree").returncode == 0:
        return f"git work tree at {git('rev-parse', '--short', 'HEAD').stdout.strip()}"
    if not snapshot:
        sys.exit("gate_run: not a git work tree (pass --snapshot to make one of what is here)")
    who = ["-c", "user.name=gate_run", "-c", "user.email=gate_run@localhost", "-c", "core.autocrlf=false"]
    for args in (["init", "-q"], ["add", "-A"], [*who, "commit", "-q", "--no-verify", "-m", "gate_run snapshot"]):
        done = git(*args)
        if done.returncode:
            sys.exit(f"gate_run: git {' '.join(args)} failed: {done.stdout}{done.stderr}")
    return "a copy of HEAD's files, made a git repository by --snapshot (one commit of what was there)"


def probe_python(env: dict[str, str]) -> dict:
    """The interpreter, and its architecture, that ``uv run`` picks with this environment."""
    done = run(PROBE, ROOT, env, echo=False)
    lines = done["tail"]
    if done["exit"] or len(lines) < 3:
        return {"exit": done["exit"], "tail": lines}
    return {"executable": lines[-3], "machine": lines[-2], "version": lines[-1]}


def arm64_probe(env: dict[str, str]) -> dict:
    """uv's ARM64 pick: what installing the project there does, in a scratch environment."""
    scratch = ROOT / ".gate-run-arm64-venv"
    probe_env = {**env, "UV_PROJECT_ENVIRONMENT": str(scratch)}
    probe_env.pop("UV_PYTHON", None)
    try:
        done = run(f"uv sync --python {ARM64}", ROOT, probe_env, echo=False)
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    return {"command": done["command"], "exit": done["exit"], "tail": done["tail"]}


RERUN_NOTE = ("Not one run. `checks` holds the full run of {measured}; a check that failed in it has a "
              "`rerun`: the same check on {checkout}, a pytest check for the tests that had failed "
              "(scripts/windows/gate-rerun-tests.txt), any other check whole. ok means every check "
              "passed in the full run or in its rerun.")


def rerun(args, env: dict[str, str], where: str) -> int:
    """Only what failed in the recorded full run, run again on the code as it is now."""
    report = json.loads(args.out.read_text(encoding="utf-8"))
    tests = [line.strip() for line in args.rerun.read_text(encoding="utf-8").splitlines()
             if line.strip() and not line.startswith("#")]
    for check in report["checks"]:
        if check["exit"] == 0:
            continue
        command = check["command"]
        if " -m pytest " in command:
            command = "uv run python -m pytest -q -p scripts.windows_allowlist " + " ".join(tests)
        say(f"gate_run: rerun: {command}")
        done = run(command, ROOT, env)
        say(f"gate_run: exit {done['exit']} after {done['seconds']} s")
        check["rerun"] = {**done, "measured": datetime.date.today().isoformat(), "checkout": where}
    report["ok"] = all(c["exit"] == 0 or c["rerun"]["exit"] == 0 for c in report["checks"])
    report["rerun_note"] = RERUN_NOTE.format(measured=report["measured"], checkout=where)
    args.out.write_text(json.dumps(redacted(report), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"gate_run: ok={report['ok']} after reruns, written to {args.out}")
    return 0 if report["ok"] else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--snapshot", action="store_true")
    parser.add_argument("--arm64-probe", action="store_true")
    parser.add_argument("--workers", default="2")
    parser.add_argument("--out", type=Path, default=REPORT)
    parser.add_argument("--rerun", type=Path, metavar="FILE")
    parser.add_argument("--code", default="", help="what code a rerun ran, for the report (a commit of the repo)")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        sys.exit("gate_run: runs on native Windows only (it runs the gate as brindle does there, under cmd.exe)")

    where = checkout(args.snapshot)
    LOG.unlink(missing_ok=True)
    _log[:] = [LOG]
    checks = json.loads((ROOT / ".brindle" / "config.json").read_text(encoding="utf-8"))["checks"]
    machine = native_machine()
    env = dict(os.environ)
    env.pop("BRINDLE_BASE_BRANCH", None)
    added, why = interpreter(machine, env)
    env.update(added)
    env["PYTEST_XDIST_AUTO_NUM_WORKERS"] = args.workers
    # Failures are written down as they happen: the suite takes over an hour here.
    FAILURES.unlink(missing_ok=True)
    env["GATE_RUN_FAILURES"] = str(FAILURES)
    # The app's end-to-end check downloads its browser where it is told to: inside this copy (in a
    # folder git ignores), never in the account's own AppData, which is not this run's to fill.
    env.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(ROOT / ".venv" / "pw-browsers"))
    env["PYTEST_ADDOPTS"] = " ".join(filter(None, [env.get("PYTEST_ADDOPTS"), "-p scripts.windows.live_failures"]))
    tools = {name: shutil.which(name) for name in TOOLS}

    if args.rerun:
        return rerun(args, env, args.code or where)
    report = {"ok": False, "shell": PureWindowsPath(shell_line("x").split(" /d /s /c ", 1)[0].strip('"')).name.lower(),
              "measured": datetime.date.today().isoformat(), "machine": machine,
              "windows": platform.platform(), "checkout": where,
              "env": {**added, "PYTEST_XDIST_AUTO_NUM_WORKERS": args.workers, "BRINDLE_BASE_BRANCH": None},
              "tools": tools, "caveats": []}
    if args.arm64_probe:
        report["arm64_probe"] = arm64_probe(env)
    report["python"] = {"chosen_by": why, **probe_python(env)}
    if not tools["node"] or not tools["npm"]:
        report["caveats"].append("node or npm is not on PATH: the app checks (repo_check.py app-unit, api-schema, "
                                 "app-e2e) cannot pass here. They are run anyway, and fail, rather than left out.")
    report["ok"], report["checks"] = run_checks(checks, ROOT, env)
    if args.out.is_file():
        old = json.loads(args.out.read_text(encoding="utf-8"))
        report.update({key: old[key] for key in HAND if key in old})
    args.out.write_text(json.dumps(redacted(report), indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"gate_run: ok={report['ok']}, written to {args.out}")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
