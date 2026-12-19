#!/usr/bin/env python3
"""This repo's own app checks (.brindle/config.json), one plain command each,
so cmd.exe on native Windows runs them as /bin/sh does elsewhere:
``uv run python scripts/repo_check.py <name>``.

* ``app-unit``: the app's dependencies, then ``npx vitest run`` and ``npx tsc -b``;
* ``api-schema``: regenerates the daemon's API schema and the app's types from it
  and fails when either differs from what is committed;
* ``app-e2e``: the app's dependencies and Playwright's chromium (installed where
  PLAYWRIGHT_BROWSERS_PATH, or else Playwright's default, has none), then the
  chromium Playwright flows (CI=1).

Setup stays ``cd app && npm ci --no-audit --no-fund``: both shells read it the
same way, and brindle recognises that form to clone a base checkout's
node_modules instead of installing (brindle.build_caches).

A check about some paths (app/; src/brindle and app/src/api for the schema) is
skipped when BRINDLE_BASE_BRANCH is set and the branch leaves those paths as the
base has them. Unset, or a diff git can't make, runs it.

The pytest checks stay plain pytest lines in the config, so brindle's scoped
checks can still narrow them; scripts/windows_allowlist.py keeps them to the
tests that run on Windows.
"""
from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "app"
sys.path.insert(0, str(ROOT / "src"))
from brindle.check_scope import NOTHING_IN_SCOPE  # noqa: E402  (the gate takes no duration from a skipped run)


def unchanged(paths: list[str], base: str | None = None, cwd: Path = ROOT) -> bool:
    """Whether the branch leaves every one of ``paths`` as ``base`` (default
    BRINDLE_BASE_BRANCH) has them: only then is a check about them skipped."""
    base = os.environ.get("BRINDLE_BASE_BRANCH", "") if base is None else base
    if not base:
        return False
    return subprocess.run(["git", "diff", "--quiet", f"{base}...HEAD", "--", *paths], cwd=cwd).returncode == 0


def _run(argv: list[str], cwd: Path, env: dict[str, str] | None = None, stdout=None, stderr=None) -> int:
    """``argv``'s exit status. Its program is looked up on PATH first, so npm
    and npx (npm.cmd, npx.cmd on Windows) start without a shell."""
    sys.stdout.flush()
    program = shutil.which(argv[0]) or argv[0]
    try:
        return subprocess.run([program, *argv[1:]], cwd=cwd, env=env, stdout=stdout, stderr=stderr).returncode
    except FileNotFoundError as e:   # the program, or the directory to run it in
        print(f"repo_check: could not start {argv[0]} in {cwd}: {e}", file=sys.stderr)
        return 127


def _steps(*steps) -> int:
    """Each step (a function returning an exit status) in turn, stopping at the first that fails."""
    for step in steps:
        status = step()
        if status:
            return status
    return 0


def _app_deps() -> int:
    """The app's node modules: as installed when ``npm ls`` finds nothing missing, else ``npm ci``."""
    if _run(["npm", "ls", "--depth=0"], APP, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) == 0:
        return 0
    return _run(["npm", "ci", "--silent"], APP)


def _skipped(paths: list[str]) -> bool:
    if unchanged(paths):
        print(f"{NOTHING_IN_SCOPE}: repo_check: {' '.join(paths)} unchanged since "
              f"{os.environ['BRINDLE_BASE_BRANCH']}: skipped")
        return True
    return False


def _worker_limit(flag: str) -> list[str]:
    cpus = os.environ.get("BRINDLE_CHECK_CPUS")
    return [f"{flag}={cpus}"] if cpus else []


def app_unit() -> int:
    if _skipped(["app"]):
        return 0
    return _steps(_app_deps,
                  lambda: _run(["npx", "vitest", "run", *_worker_limit("--maxWorkers")], APP),
                  lambda: _run(["npx", "tsc", "-b"], APP))


def api_schema() -> int:
    if _skipped(["src/brindle", "app/src/api"]):
        return 0
    return _steps(lambda: _run([sys.executable, "-c", "from brindle.daemon import schema; schema.write()"], ROOT),
                  lambda: _run(["npm", "--prefix", "app", "run", "gen:api"], ROOT, stdout=subprocess.DEVNULL),
                  lambda: _run(["git", "diff", "--exit-code", "--",
                                "src/brindle/daemon/api-schema.json", "app/src/api/schema.ts"], ROOT))


def _browser_missing() -> bool:
    """Whether Playwright's chromium is missing from where Playwright looks for it
    (PLAYWRIGHT_BROWSERS_PATH, else its default). A dry run that names no install
    location counts as missing: the install itself skips what is already there."""
    dry = subprocess.run([shutil.which("npx") or "npx", "playwright", "install", "--dry-run", "chromium"],
                         cwd=APP, capture_output=True, text=True, errors="replace")
    places = [line.split(":", 1)[1].strip() for line in dry.stdout.splitlines()
              if line.strip().startswith("Install location:")]
    return dry.returncode != 0 or not places or not all(Path(p).is_dir() for p in places)


def _app_browser() -> int:
    """Playwright's chromium, installed when missing. Not for a worker whose browsers
    brindle disabled (BRINDLE_NO_BROWSER): app/playwright.config.ts stops that run itself."""
    if os.environ.get("BRINDLE_NO_BROWSER") or not _browser_missing():
        return 0
    return _run(["npx", "playwright", "install", "chromium"], APP)


def app_e2e() -> int:
    if _skipped(["app"]):
        return 0
    env = {**os.environ, "CI": "1"}
    return _steps(_app_deps, _app_browser,
                  lambda: _run(["npx", "playwright", "test", "--project=chromium", "e2e/flows.e2e.ts",
                                *_worker_limit("--workers")], APP, env=env))


COMMANDS = {"app-unit": app_unit, "api-schema": api_schema, "app-e2e": app_e2e}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", choices=sorted(COMMANDS))
    return COMMANDS[parser.parse_args(argv).command]()


if __name__ == "__main__":
    raise SystemExit(main())
