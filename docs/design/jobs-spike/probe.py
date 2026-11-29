"""Replay representative output and measure one jobs polling pass."""

import os
import platform
import re
import sqlite3
from statistics import median, quantiles
from time import perf_counter, process_time


ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
PERCENT = re.compile(r"\[\s*(\d{1,3})%\]\s*$")
DOTS = re.compile(r"^[.FsxXEf]+$")
INSTALL = re.compile(
    r"Progress: resolved (\d+), reused (\d+), downloaded (\d+), added (\d+)"
)


class Progress:
    def __init__(self, kind):
        self.kind = kind
        self.partial = ""
        self.seen = set()
        self.markers = {}
        self.last = 0

    def advances(self, name, value):
        if value <= self.markers.get(name, 0):
            return False
        self.markers[name] = value
        return True

    def distinct(self, value):
        if not value or value in self.seen:
            return False
        self.seen.add(value)
        return True

    def record(self, raw):
        line = ANSI.sub("", raw).strip()
        if self.kind == "pytest":
            percent = PERCENT.search(line)
            if percent and int(percent[1]) <= 100:
                return self.advances("pytest percent", int(percent[1]))
        if self.kind == "js":
            suite = re.fullmatch(r"(?:PASS|FAIL|✓|×)\s+(\S+).*", line)
            if suite:
                return self.distinct(("suite", suite[1]))
        if self.kind == "cargo":
            test = re.fullmatch(r"test (\S+) \.\.\. (?:ok|FAILED|ignored).*", line)
            if test:
                return self.distinct(("test", test[1]))
        if self.kind == "install":
            install = INSTALL.search(line)
            if install:
                return any([
                    self.advances(name, int(value))
                    for name, value in zip(
                        ("resolved", "reused", "downloaded", "added"), install.groups()
                    )
                ])
        return self.distinct(line)

    def feed(self, chunk, now):
        *complete, self.partial = re.split(r"[\r\n]", self.partial + chunk)
        progress = False
        for line in complete:
            progress |= self.record(line)
        # pytest can emit a run of dots and remain on that same line for minutes.
        partial = ANSI.sub("", self.partial).strip()
        if self.kind == "pytest" and DOTS.fullmatch(partial):
            progress |= self.advances("pytest dot run", len(partial))
        if progress:
            self.last = now
        return progress

    def health(self, now, window=90, expected=900):
        if now >= expected:
            return "overdue"
        if now - self.last >= window:
            return "stale"
        return "healthy" if self.last else "starting"


def replay(name, kind, chunks, expected_events):
    progress = Progress(kind)
    events = [progress.feed(chunk, 10 * i) for i, chunk in enumerate(chunks, 1)]
    assert events == expected_events, (name, events)
    print(f"{name}: {''.join('+' if event else '.' for event in events)}")
    return progress


def replay_all():
    replay("pytest -q (recorded)", "pytest", [
        "..                                                                       [100%]\n",
        "2 passed in 0.01s\n",
    ], [True, True])
    replay("pytest -vv (recorded)", "pytest", [
        "docs/design/jobs-spike/probe.py::test_partial_line PASSED                [ 50%]\n",
        "docs/design/jobs-spike/probe.py::test_overdue_with_progress PASSED       [100%]\n",
    ], [True, True])
    replay("pytest -q", "pytest", ["..", "..", " [ 50%]\n", ".... [100%]\n",
                                   ".... [ 50%]\n"], [True, True, True, True, False])
    replay("pytest verbose", "pytest", [
        "tests/test_api.py::test_get PASSED [ 50%]\n",
        "tests/test_api.py::test_post PASSED [100%]\n",
        "tests/test_api.py::test_post PASSED [100%]\n",
    ], [True, True, False])
    replay("jest", "js", [
        "\x1b[32mPASS\x1b[0m test/main.test.ts\n",
        "PASS test/main.test.ts\n", "PASS test/cli.test.ts\n",
    ], [True, False, True])
    replay("vitest", "js", [
        " ✓ src/app.test.ts (2 tests) 12ms\n",
        " ✓ src/app.test.ts (2 tests) 14ms\n",
        " ✓ src/db.test.ts (3 tests) 4ms\n",
    ], [True, False, True])
    replay("cargo test", "cargo", [
        "test api::round_trip ... ok\n", "test api::round_trip ... ok\n",
        "test cli::main ... FAILED\n",
    ], [True, False, True])
    replay("npm install", "install", [
        "npm warn deprecated inflight@1.0.6: This module is not supported\n",
        "", "added 46 packages in 2s\n",
    ], [True, False, True])
    replay("pnpm install", "install", [
        "Progress: resolved 8, reused 0, downloaded 0, added 0\r",
        "Progress: resolved 8, reused 0, downloaded 0, added 0\r",
        "Progress: resolved 8, reused 1, downloaded 2, added 3\n",
    ], [True, False, True])
    loop = replay("two-line loop", "generic", [
        "connecting\n", "connection closed\n", "connecting\n", "connection closed\n",
    ], [True, True, False, False])
    assert loop.health(110) == "stale"
    quiet = replay("quiet phase", "generic", ["Compiling core\n", "", ""],
                   [True, False, False])
    states = [quiet.health(80), quiet.health(100)]
    assert states == ["healthy", "stale"]
    print(f"loop at 110s: {loop.health(110)}; quiet at 80s/100s: {' / '.join(states)}")
    quiet.feed("Linking core\n", 899)
    assert quiet.health(900) == "overdue"
    print(f"recent progress at deadline: {quiet.health(900)}")


def test_partial_line():
    progress = Progress("generic")
    assert not progress.feed("Processing", 10)
    assert progress.feed(" input\n", 20)
    assert not progress.feed("Processing input\r\n", 30)


def test_overdue_with_progress():
    progress = Progress("install")
    assert progress.feed("Progress: resolved 2, reused 0, downloaded 1, added 1\r", 899)
    assert progress.health(900) == "overdue"


def poll(db, states):
    for job_id, offset in db.execute("SELECT id, offset FROM jobs WHERE active = 1"):
        # Simulate new output on disk. All jobs read the same warmed file;
        # each has its own cursor and parser.
        with open(__file__, "rb") as log:
            log.seek(offset)
            chunk = log.read(4096)
        if chunk:
            states[job_id].feed(chunk.decode(), 30)
            db.execute("UPDATE jobs SET offset = ? WHERE id = ?", (offset + len(chunk), job_id))
        states[job_id].health(30)
    db.commit()


def benchmark(size, active):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY, active INTEGER, offset INTEGER)")
    db.execute("CREATE INDEX jobs_active ON jobs (active)")
    db.executemany("INSERT INTO jobs VALUES (?, 1, 0)", ((i,) for i in range(size)))
    db.commit()
    wall, cpu = [], []
    offset = 0 if active else os.path.getsize(__file__)
    for _ in range(25):
        states = [Progress("generic") for _ in range(size)]
        db.execute("UPDATE jobs SET offset = ?", (offset,))
        db.commit()
        start, cpu_start = perf_counter(), process_time()
        poll(db, states)
        cpu.append((process_time() - cpu_start) * 1000)
        wall.append((perf_counter() - start) * 1000)
    db.close()
    p95 = quantiles(wall, n=20, method="inclusive")[-1]
    print(f"{size:4} {'4 KiB' if active else 'quiet':>5} "
          f"{median(wall):8.3f} {p95:8.3f} {median(cpu):8.3f}")


if __name__ == "__main__":
    replay_all()
    print(platform.platform(), f"Python {platform.python_version()}", f"SQLite {sqlite3.sqlite_version}")
    print("jobs  data  wall p50  wall p95  CPU p50 (ms)")
    for size in (1, 10, 100, 1000):
        for active in (False, True):
            benchmark(size, active)
