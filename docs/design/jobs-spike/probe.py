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
JEST_SUITE = re.compile(r"^(?:PASS|FAIL)\s+(.+)$")
VITEST_SUITE = re.compile(r"^[✓×]\s+(.+?)\s+\(\d+ tests?\b")
JS_TEST = re.compile(r"^[✓×✕√]\s+(.+)$")
JS_DURATION = re.compile(r"\s+\(\d+(?:\.\d+)?\s*m?s\)$|\s+\d+(?:\.\d+)?\s*m?s$")
INSTALL = re.compile(
    r"Progress: resolved (\d+), reused (\d+), downloaded (\d+), added (\d+)"
)


class Progress:
    def __init__(self, kind):
        self.kind = kind
        self.partial = ""
        self.seen = set()
        self.markers = {}
        self.jest_suite = None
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
            suite = JEST_SUITE.match(line)
            if suite:
                self.jest_suite = JS_DURATION.sub("", suite[1])
                return self.distinct(("suite", self.jest_suite))
            suite = VITEST_SUITE.match(line)
            if suite:
                return self.distinct(("suite", suite[1]))
            test = JS_TEST.fullmatch(line)
            if test:
                name = JS_DURATION.sub("", test[1])
                scope = None if " > " in name else self.jest_suite
                return self.distinct(("test", scope, name))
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
        "...                                                                      [100%]\n",
        "3 passed in 0.01s\n",
    ], [True, True])
    replay("pytest -vv (recorded)", "pytest", [
        "docs/design/jobs-spike/probe.py::test_partial_line PASSED                [ 33%]\n",
        "docs/design/jobs-spike/probe.py::test_overdue_with_progress PASSED       [ 66%]\n",
        "docs/design/jobs-spike/probe.py::test_javascript_progress_uses_the_complete_test_name PASSED [100%]\n",
    ], [True, True, True])
    replay("pytest -q", "pytest", ["..", "..", " [ 50%]\n", ".... [100%]\n",
                                   ".... [ 50%]\n"], [True, True, True, True, False])
    replay("pytest verbose", "pytest", [
        "tests/test_api.py::test_get PASSED [ 50%]\n",
        "tests/test_api.py::test_post PASSED [100%]\n",
        "tests/test_api.py::test_post PASSED [100%]\n",
    ], [True, True, False])
    # Published console capture: https://github.com/jestjs/jest/issues/11617
    replay("jest (recorded excerpt)", "js", [
        " PASS  tests/some-other.test.js\n", "  ✓ should succeed (2 ms)\n",
        " FAIL  tests/bigint.test.js\n",
    ], [True, True, True])
    replay("jest per-test regression", "js", [
        "\x1b[32mPASS\x1b[0m test/api.test.js\n",
        "  ✓ returns 404 (3 ms)\n", "  ✓ returns 403 (2 ms)\n", "  ✓ returns 404 (4 ms)\n",
    ], [True, True, True, False])
    replay("vitest default (recorded excerpt)", "js", [
        " ✓ src/api/paneText.test.ts (4 tests) 114ms\n",
        " ✓ src/lib/deeplink.test.ts (21 tests) 257ms\n",
    ], [True, True])
    replay("vitest verbose (recorded excerpt)", "js", [
        " ✓ src/lib/deeplink.test.ts > refuses another scheme 0ms\n",
        " ✓ src/lib/deeplink.test.ts > refuses another kind of brindle link 0ms\n",
        " ✓ src/lib/deeplink.test.ts > refuses a token cut short 0ms\n",
    ], [True, True, True])
    replay("vitest timing redraw (synthetic)", "js", [
        " ✓ src/lib/deeplink.test.ts > refuses another scheme 1ms\n",
        " ✓ src/lib/deeplink.test.ts > refuses another scheme 2ms\n",
    ], [True, False])
    replay("cargo test (recorded excerpt)", "cargo", [
        "test rejects_invalid_progress ... ok\n", "test parses_progress ... ok\n",
    ], [True, True])
    replay("cargo test (repeated line)", "cargo", [
        "test api::round_trip ... ok\n", "test api::round_trip ... ok\n",
        "test cli::main ... FAILED\n",
    ], [True, False, True])
    replay("npm install (recorded excerpt)", "install", [
        "", "added 1 package in 428ms\n",
    ], [False, True])
    # Published console capture: https://github.com/pnpm/pnpm/issues/8570
    pnpm = replay("pnpm install (recorded hang)", "install", [
        "Progress: resolved 556, reused 551, downloaded 0, added 0\n", "",
    ], [True, False])
    assert pnpm.health(100) == "stale"
    print(f"pnpm hang at 100s: {pnpm.health(100)}")
    replay("pnpm counters (synthetic)", "install", [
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


def test_javascript_progress_uses_the_complete_test_name():
    progress = Progress("js")
    assert progress.feed("PASS test/api.test.js\n", 10)
    assert progress.feed("  ✓ returns 404 (3 ms)\n", 20)
    assert progress.feed("  ✓ returns 403 (2 ms)\n", 30)
    assert not progress.feed("  ✓ returns 404 (4 ms)\n", 40)
    assert progress.feed(" ✓ src/api.test.ts > routes > returns 404 3ms\n", 50)
    assert progress.feed(" ✓ src/api.test.ts > routes > returns 403 2ms\n", 60)
    assert not progress.feed(" ✓ src/api.test.ts > routes > returns 404 4ms\n", 70)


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
