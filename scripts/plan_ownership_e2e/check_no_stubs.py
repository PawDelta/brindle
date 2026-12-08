#!/usr/bin/env python3
"""Fail on any stub, placeholder or switched-off path left in the plan-ownership work.

    python scripts/plan_ownership_e2e/check_no_stubs.py [LIST] [--brindle DIR] [--web DIR]

LIST defaults to the stubs.txt beside this script. The pawdelta-web checkout is
``--web``, else ``$PAWDELTA_WEB`` (or ``$PLAN_E2E_WEB``); with neither it exits 2
saying so, rather than scan whatever checkout is nearby.

The list file names what to scan and what must be gone, one entry per line
(a line starting with ``#`` is a comment, blank lines are skipped):

    scan  <repo> <glob>             files to scan with the generic markers below
    gone  <repo> <glob> <regex>     a stub the specification step made: <regex> must match nothing
    allow <repo> <glob> <regex>     a generic-marker hit that is not a stub (say why in a comment)

``<repo>`` is ``brindle`` or ``web`` (pawdelta-web); ``<glob>`` is relative to
that repo (``**`` for any depth). The generic markers: ``NotImplementedError``,
``not implemented``, ``STUB``/``stub:``, ``TODO(plan-ownership)``,
``FIXME``, ``XXX``, ``placeholder``, ``pytest.skip``/``.skip(`` in the
scanned files, ``it.skip``/``test.todo``, and a branch switched off with
``if False:`` or ``if 0:``.

Prints every finding as ``repo:path:line: text`` and exits 1 when there is
any, 2 when the list file is wrong, 0 when clean.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
from pathlib import Path

GENERIC = [
    re.compile(r"\bNotImplementedError\b"),
    re.compile(r"not[ _-]implemented", re.I),
    re.compile(r"\bSTUB\b|\bstub:", re.I),
    re.compile(r"TODO\(plan-ownership\)", re.I),
    re.compile(r"\bFIXME\b|\bXXX\b"),
    re.compile(r"\bplaceholder\b", re.I),
    re.compile(r"pytest\.skip|\.skip\(|\bit\.skip\b|\btest\.todo\b|\bdescribe\.skip\b"),
    re.compile(r"^\s*if\s+(False|0)\s*:"),
]


def default_root(name: str) -> Path | None:
    """The checkout to scan: this repository for brindle; for pawdelta-web the one PAWDELTA_WEB
    (or PLAN_E2E_WEB) names, or None. No guess at a checkout nearby: the server's ownership code
    lives on a branch, and scanning some other checkout would check the wrong code."""
    if name == "brindle":
        return Path(__file__).resolve().parent.parent.parent
    named = os.environ.get("PAWDELTA_WEB") or os.environ.get("PLAN_E2E_WEB")
    return Path(named) if named else None


def files(root: Path, glob: str) -> list[Path]:
    return sorted(p for p in root.glob(glob) if p.is_file() and ".git" not in p.parts and "node_modules" not in p.parts)


def parse(path: Path) -> tuple[list, list, list, list[str]]:
    scans, gones, allows, errors = [], [], [], []
    for n, raw in enumerate(path.read_text().splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):        # whole-line comments only: a regex may hold '#'
            continue
        parts = line.split(None, 3)
        kind = parts[0]
        if kind == "scan" and len(parts) == 3 and parts[1] in ("brindle", "web"):
            scans.append((parts[1], parts[2]))
        elif kind in ("gone", "allow") and len(parts) == 4 and parts[1] in ("brindle", "web"):
            try:
                (gones if kind == "gone" else allows).append((parts[1], parts[2], re.compile(parts[3])))
            except re.error as e:
                errors.append(f"{path}:{n}: bad regex: {e}")
        else:
            errors.append(f"{path}:{n}: expected 'scan <repo> <glob>' or 'gone|allow <repo> <glob> <regex>'")
    return scans, gones, allows, errors


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("list", type=Path, nargs="?", default=Path(__file__).resolve().parent / "stubs.txt",
                    help="the list file (default: stubs.txt beside this script)")
    ap.add_argument("--brindle", type=Path, default=None)
    ap.add_argument("--web", type=Path, default=None)
    args = ap.parse_args()
    named = {"brindle": args.brindle or default_root("brindle"), "web": args.web or default_root("web")}
    roots = {repo: root.resolve() for repo, root in named.items() if root is not None}
    scans, gones, allows, errors = parse(args.list)
    for repo in ("brindle", "web"):
        if not any(r == repo for r, *_ in scans + gones):
            continue
        if repo not in roots:
            errors.append("which pawdelta-web checkout to scan? set PAWDELTA_WEB (or PLAN_E2E_WEB) to it, "
                          "or pass --web DIR")
        elif not roots[repo].is_dir():
            errors.append(f"no {repo} checkout at {roots[repo]}")
    if errors:
        print("\n".join(errors), file=sys.stderr)
        return 2

    findings: list[str] = []

    def allowed(repo: str, rel: str, text: str) -> bool:
        return any(r == repo and Path(rel).match(g) and rx.search(text) for r, g, rx in allows)

    for repo, glob in scans:
        matched = files(roots[repo], glob)
        if not matched:
            findings.append(f"{repo}:{glob}: the scan matches no file (a wrong path hides stubs)")
        for path in matched:
            rel = str(path.relative_to(roots[repo]))
            try:
                lines = path.read_text(errors="replace").splitlines()
            except OSError as e:
                findings.append(f"{repo}:{rel}: unreadable ({e})")
                continue
            for n, text in enumerate(lines, 1):
                if any(rx.search(text) for rx in GENERIC) and not allowed(repo, rel, text):
                    findings.append(f"{repo}:{rel}:{n}: {text.strip()[:160]}")
    for repo, glob, rx in gones:
        for path in files(roots[repo], glob):
            rel = str(path.relative_to(roots[repo]))
            for n, text in enumerate(path.read_text(errors="replace").splitlines(), 1):
                if rx.search(text):
                    findings.append(f"{repo}:{rel}:{n}: stub still here: {text.strip()[:160]}")
    for f in findings:
        print(f)
    print(f"{len(findings)} finding(s)" if findings else "no stubs found", file=sys.stderr)
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
