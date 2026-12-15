#!/usr/bin/env python3
"""Remove what a plan-ownership e2e run left behind, when it couldn't clean up itself
(killed with SIGKILL, the machine slept through it, or it was run with --keep).

    uv run python scripts/plan_ownership_e2e/cleanup.py            # every run under the cache not in progress
    uv run python scripts/plan_ownership_e2e/cleanup.py RUN_DIR    # just that one

For each run it stops the run's private tmux servers (tmux -L pe2e-<tag>-*) and
every process started in its folder, removes Claude Code's transcripts and
.claude.json entries for its folders, and deletes the folder. It touches nothing
outside the run's own folders and names: never ~/.brindle, the person's
daemon or their tmux server. Exits 1 if anything is still left.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from common import cache_dir  # noqa: E402
from harness import Run, owner_alive  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("runs", nargs="*", type=Path, help="run dirs (default: every run-* under the cache)")
    args = ap.parse_args()
    runs = args.runs or sorted((cache_dir() / "runs").glob("run-*"))
    left: list[str] = []
    for run in runs:
        if not run.name.startswith("run-"):
            print(f"skipping {run}: not a run dir", file=sys.stderr)
            continue
        if not args.runs and owner_alive(run):
            print(f"skipping {run}: its run.py is still running (name it to sweep it anyway)", file=sys.stderr)
            continue
        got = Run.sweep(run)
        left += got
        print(f"{run}: {'cleaned' if not got else 'LEFT: ' + '; '.join(got)}")
    if not runs:
        print("no runs to clean")
    return 1 if left else 0


if __name__ == "__main__":
    sys.exit(main())
