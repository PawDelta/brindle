"""Run a CI pytest shard, repeating only tests that exceeded the duration limit."""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from brindle import duration_rerun


def main(args: list[str]) -> int:
    command = [sys.executable, "-m", "pytest", *args]
    with TemporaryDirectory(prefix="brindle-ci-duration-") as directory:
        folder = Path(directory)
        report = str(folder / "first.jsonl")
        env = {**os.environ, duration_rerun.REPORT_ENV: report}
        env.pop(duration_rerun.RERUN_ENV, None)
        first = subprocess.run(command, env=env)
        if first.returncode != 1:
            return first.returncode

        found = duration_rerun.over_limit_only(duration_rerun.read(report))
        if found is None:
            return first.returncode
        limit, wanted = found
        selected = folder / "selected.json"
        selected.write_text(json.dumps(sorted(wanted)))
        again = str(folder / "second.jsonl")
        env.update({duration_rerun.REPORT_ENV: again, duration_rerun.RERUN_ENV: str(selected)})
        print(f"{duration_rerun.NOTE} of {len(wanted)} test(s) over {limit:g}s", flush=True)

        # Keep the first pass's complete JUnit and coverage data for CI's artifacts.
        second = subprocess.run([*command, "--no-cov", f"--junitxml={folder / 'second.xml'}"], env=env)
        why, times = duration_rerun.verdict(duration_rerun.read(again), wanted, limit)
        for line in duration_rerun.timing_lines(wanted, times):
            print(line)
        if why or second.returncode:
            print(f"{duration_rerun.NOTE} did not clear it: {why or f'pytest exited {second.returncode}'}")
            return first.returncode
        print(f"{duration_rerun.NOTE} passed: each ran within {limit:g}s alone")
        return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
