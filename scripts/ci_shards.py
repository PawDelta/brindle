"""The CI test jobs' shards, balanced by measured time, on Linux, macOS and Windows.

SHARDS is the one place each system's shard count lives: ci.yml's test matrices come from
`ci_shards.py matrix`, and each job takes its share with the count its matrix entry carries
(scripts/pytest_shard.py on Linux and macOS, scripts/windows/known_failures.py run on Windows).

A shard is a set of whole test files. The files are dealt longest first, each to the shard with
the least time so far (ties to the lower shard), from the per-file seconds of real CI runs in
scripts/ci_timings/<system>.json; a file the timings don't name (a new test file) counts as the
median file. Every file lands in exactly one shard, and no shard ends more than the longest single
file above the mean (the longest-first deal's guarantee).

Usage (stdlib only):
  ci_shards.py matrix                     the matrices ci.yml's test jobs run, as GITHUB_OUTPUT lines
  ci_shards.py plan SYSTEM [--max N]      the predicted longest job for 1..N shards (MODEL below)
  ci_shards.py timings RUN [RUN ...] [--repo OWNER/NAME]
                                          rewrite scripts/ci_timings/*.json from those ci.yml runs'
                                          artifacts: windows-results-* (Windows), timings-* (Linux, macOS)

A file's seconds are the sum of its tests' (setup, call and teardown), the median over the runs; on Linux
and macOS a serial test's seconds count MODEL's parallel factor times, as the job pays them. On Windows
the files ONE_WORKER names run on one worker each, and the plan counts their seconds as a floor.
"""
from __future__ import annotations

import argparse
import heapq
import json
import statistics
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Iterable

ROOT = Path(__file__).resolve().parent.parent
TIMINGS = Path(__file__).resolve().parent / "ci_timings"
SHARDS = {"linux": 14, "macos": 14, "windows": 18}
RUNNERS = {"linux": "ubuntu-latest", "macos": "macos-latest", "windows": "windows-latest"}
# Per system, from job and step timings (scripts/windows/ci-shards.md, Measured): the seconds a job
# spends whatever its share (runner set-up, checkout, uv, tmux or psmux, pytest's start-up and
# collection, the serial pass), and how many test-seconds one second of the job's wall clock covers.
MODEL = {"linux": (46.0, 2.23), "macos": (52.0, 1.58), "windows": (88.0, 2.49)}
# Test files whose tests slow each other down when several run at once (real psmux panes on the 4-vCPU
# Windows runner): their part runs all of a file's tests on one xdist worker, beside the other workers
# (known_failures.py run, through suite_triage.py's scheduler), and the plan counts the file's seconds as
# a floor under its job. Measured: scripts/windows/ci-shards.md, Heavy files.
ONE_WORKER = {"windows": frozenset({"tests/test_sessions.py"})}


def test_files(root: Path = ROOT) -> list[str]:
    """The suite's test files, as known_failures.py run and pytest's collection find them."""
    return sorted(p.relative_to(root).as_posix() for p in (Path(root) / "tests").rglob("test_*.py"))


def read_timings(path: Path) -> dict[str, float]:
    """A timings file's per-file seconds; none when it is missing."""
    if not Path(path).is_file():
        return {}
    return {file: float(s) for file, s in json.loads(Path(path).read_text(encoding="utf-8"))["seconds"].items()}


def load(system: str, folder: Path = TIMINGS) -> dict[str, float]:
    return read_timings(Path(folder) / f"{system}.json")


def weights(files: Iterable[str], seconds: dict[str, float]) -> dict[str, float]:
    """Each file's measured seconds; a file with none, the median of the measured ones."""
    files = sorted(set(files))
    known = [seconds[f] for f in files if f in seconds] or list(seconds.values())
    median = statistics.median(known) if known else 1.0
    return {f: seconds.get(f, median) for f in files}


def assign(files: Iterable[str], seconds: dict[str, float], count: int) -> list[list[str]]:
    """The files in `count` shards, longest first onto the lightest shard so far."""
    if count < 1:
        raise ValueError("a shard count is at least 1")
    weight = weights(files, seconds)
    shards: list[list[str]] = [[] for _ in range(count)]
    heap = [(0.0, index) for index in range(count)]
    for file in sorted(weight, key=lambda f: (-weight[f], f)):
        load_so_far, index = heapq.heappop(heap)
        shards[index].append(file)
        heapq.heappush(heap, (load_so_far + weight[file], index))
    return [sorted(shard) for shard in shards]


def loads(shards: list[list[str]], seconds: dict[str, float]) -> list[float]:
    weight = weights([f for shard in shards for f in shard], seconds)
    return [sum(weight[f] for f in shard) for shard in shards]


def share(files: Iterable[str], seconds: dict[str, float], index: int, count: int) -> list[str]:
    """Shard `index` (from 1) of `count`."""
    if not 1 <= index <= count:
        raise ValueError(f"shard {index} of {count}: expected 1 <= INDEX <= COUNT")
    return assign(files, seconds, count)[index - 1]


def matrices(shards: dict[str, int] = SHARDS) -> dict[str, dict]:
    """ci.yml's matrices: the Linux and macOS test job's, and the Windows parts'."""
    posix = [{"system": system, "os": RUNNERS[system], "shard": k, "shards": shards[system]}
             for system in ("linux", "macos") for k in range(1, shards[system] + 1)]
    windows = [{"part": k, "parts": shards["windows"]} for k in range(1, shards["windows"] + 1)]
    return {"posix": {"include": posix}, "windows": {"include": windows}}


def job_seconds(system: str, shards: list[list[str]], seconds: dict[str, float]) -> list[float]:
    """Each shard's job seconds by MODEL: its share spread over the workers, but no less than its
    ONE_WORKER file's seconds, which one worker runs end to end."""
    overhead, parallel = MODEL[system]
    weight = weights([f for shard in shards for f in shard], seconds)
    pinned = ONE_WORKER.get(system, frozenset())
    return [overhead + max(share / parallel, max((weight[f] for f in shard if f in pinned), default=0.0))
            for shard, share in zip(shards, loads(shards, seconds))]


def predicted(system: str, count: int, files: list[str] | None = None) -> float:
    """Seconds of the longest job with `count` shards, by MODEL."""
    seconds = load(system)
    files = test_files() if files is None else files
    return max(job_seconds(system, assign(files, seconds, count), seconds))


# -- timings from CI runs

def _module_files(root: Path) -> dict[str, str]:
    """Each test file by its dotted module name, as junit XML's classname starts."""
    return {f.removesuffix(".py").replace("/", "."): f for f in test_files(root)}


def junit_seconds(xml: Path, modules: dict[str, str]) -> dict[str, float]:
    """Per test file, the seconds of its tests in one pytest junit XML report."""
    found: dict[str, float] = {}
    for case in ET.parse(xml).getroot().iter("testcase"):
        parts = case.get("classname", "").split(".")
        for end in range(len(parts), 0, -1):
            file = modules.get(".".join(parts[:end]))
            if file:
                found[file] = found.get(file, 0.0) + float(case.get("time") or 0)
                break
    return found


def windows_seconds(result: Path) -> dict[str, float]:
    """Per test file, the seconds of its tests in one suite_triage.py result file."""
    run = json.loads(Path(result).read_text(encoding="utf-8"))
    if "file" not in run or "tests" not in run:
        return {}
    return {run["file"]: sum(float(t.get("seconds") or 0) for t in run["tests"].values())}


def read_run(folder: Path, root: Path = ROOT) -> dict[str, dict[str, float]]:
    """Per system, per test file, its seconds in one run's downloaded artifacts (one folder each)."""
    modules = _module_files(root)
    found: dict[str, dict[str, float]] = {}
    for artifact in sorted(p for p in Path(folder).iterdir() if p.is_dir()):
        name = artifact.name
        if name.startswith("windows-results-"):
            system, files = "windows", [windows_seconds(p) for p in sorted(artifact.glob("*.json"))]
        elif name.startswith("timings-"):
            system = name.split("-")[1]
            # The serial pass runs one test at a time, the parallel one several: a serial second
            # costs the job as much as `parallel` test-seconds in the workers.
            files = [{f: s * (MODEL[system][1] if p.name.startswith("serial") else 1)
                      for f, s in junit_seconds(p, modules).items()} for p in sorted(artifact.glob("*.xml"))]
        else:
            continue
        for per_file in files:
            for file, seconds in per_file.items():
                found.setdefault(system, {})[file] = found.get(system, {}).get(file, 0.0) + seconds
    return found


def merge(runs: list[dict[str, float]]) -> dict[str, float]:
    """Each file's median over the runs that timed it: one run where the file was slowed (a starved
    part, a slow runner) does not set its weight, as it would a mean's."""
    files = sorted({f for run in runs for f in run})
    return {f: round(statistics.median(run[f] for run in runs if f in run), 1) for f in files}


def write(system: str, seconds: dict[str, float], runs: list[str], folder: Path = TIMINGS) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{system}.json"
    body = {"runs": runs, "seconds": dict(sorted(seconds.items()))}
    path.write_text(json.dumps(body, indent=0) + "\n", encoding="utf-8")
    return path


def timings(run_ids: list[str], repo: str | None) -> int:
    per_system: dict[str, list[dict[str, float]]] = {}
    sources: dict[str, list[str]] = {}
    with tempfile.TemporaryDirectory(prefix="ci-timings-") as scratch:
        for run in run_ids:
            folder = Path(scratch) / run
            for pattern in ("windows-results-*", "timings-*"):
                command = ["gh", "run", "download", run, "--pattern", pattern, "--dir", str(folder)]
                done = subprocess.run(command + (["--repo", repo] if repo else []),
                                      capture_output=True, text=True, stdin=subprocess.DEVNULL)
                if done.returncode:
                    print(f"run {run}, {pattern}: nothing downloaded ({done.stderr.strip()[:200]})")
            if not folder.is_dir():
                continue
            for system, seconds in read_run(folder).items():
                per_system.setdefault(system, []).append(seconds)
                sources.setdefault(system, []).append(run)
    if not per_system:
        print("no timings in those runs")
        return 1
    for system, runs in sorted(per_system.items()):
        path = write(system, merge(runs), sources[system])
        print(f"{path.relative_to(ROOT).as_posix()}: {len(merge(runs))} files from run(s) {', '.join(sources[system])}")
    return 0


def plan(system: str, most: int) -> int:
    files = test_files()
    seconds = load(system)
    weight = weights(files, seconds)
    overhead, parallel = MODEL[system]
    print(f"{system}: {len(files)} files, {sum(weight.values()):.0f} test-seconds, longest file "
          f"{max(weight.values()):.0f} s; job = {overhead:.0f} s + share / {parallel}")
    pinned = sorted(ONE_WORKER.get(system, ()))
    if pinned:
        print("  on one worker each (a floor under their job): "
              + ", ".join(f"{f} {weight.get(f, 0):.0f} s" for f in pinned))
    for count in range(1, most + 1):
        shards = assign(files, seconds, count)
        shares = loads(shards, seconds)
        mark = "  <- SHARDS" if count == SHARDS[system] else ""
        print(f"  {count:2d} shards: longest share {max(shares):6.0f} test-s (mean {statistics.mean(shares):6.0f}), "
              f"longest job {max(job_seconds(system, shards, seconds)) / 60:4.1f} min{mark}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("matrix")
    planning = commands.add_parser("plan")
    planning.add_argument("system", choices=sorted(SHARDS))
    planning.add_argument("--max", type=int, default=24)
    fetching = commands.add_parser("timings")
    fetching.add_argument("runs", nargs="+")
    fetching.add_argument("--repo", default=None, help="OWNER/NAME (default: gh's, from the checkout)")
    args = parser.parse_args(argv)
    if args.command == "matrix":
        for name, matrix in matrices().items():
            print(f"{name}={json.dumps(matrix, separators=(',', ':'))}")
        return 0
    if args.command == "plan":
        return plan(args.system, args.max)
    return timings(args.runs, args.repo)


if __name__ == "__main__":
    sys.exit(main())
