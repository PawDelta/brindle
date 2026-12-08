"""Rewrite a goal file's milestone checks so they run on Windows as well as
here: brindle runs checks under cmd.exe there, which has no grep, test, xargs
or single quotes, and a standard Windows Python has no ``python3``.

    port_goal_checks.py GOAL.md              show what would change (writes nothing)
    port_goal_checks.py GOAL.md --verify     also run each old and new check here and compare
    port_goal_checks.py GOAL.md --apply      verify, then write (the original is kept beside it)

Nothing is written unless every check is portable afterwards (by brindle's own
rule, spawn.check_refusal's, and with no POSIX-only program left) and every
rewritten check gives the same pass or fail here as the one it replaces. A check
no rule covers stops the run. Only ``check:`` lines change.
"""
from __future__ import annotations

import argparse
import hashlib
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from brindle import spawn

TOOL = "uv run python scripts/portable_check.py"
POSIX_PROGRAMS = {"grep", "test", "xargs", "sed", "awk", "tr", "cut", "head", "tail", "cat", "ls", "sh", "bash",
                  "python3", "!"}
CARGO_PASSED = " 2>&1 | grep -qE 'test result: ok\\. [1-9][0-9]* passed'"
CI_JOB = re.compile(
    r"gh run list --workflow (\S+) --branch (\S+) --limit 1 --json databaseId --jq '\.\[0\]\.databaseId' \| "
    r"xargs -I\{\} gh run view \{\} --json jobs --jq '\[\.jobs\[\]\|select\(\.name==\"([^\"]+)\"\)\|\.conclusion\]\|\.\[0\]' \| "
    r"grep -q success")
NO_USE = re.compile(r"! grep -rnE '([^']+)' (\S+) --include=\*\.py \| grep -v (\S+)")
WORD = r"[A-Za-z0-9_./-]+"
# A repair, not only a port: this check opens tests/windows_allowlist.txt before it looks at the
# part's status, so it has crashed since that file was deleted, whatever the status says.
TRIAGE_PART = re.compile(
    r"python3 -c \"import json,sys; d=json\.load\(open\('scripts/windows/suite-triage\.json'\)\); "
    r"p=\[x for x in d\['fix_split'\] if x\['order'\]==(\d+)\]\[0\]; "
    r"a=\{l\.strip\(\) for l in open\('tests/windows_allowlist\.txt'\)\}; t=p\.get\('test_files'\) or \[\]; "
    r"sys\.exit\(0 if p\.get\('status'\)=='done' or \(t and all\(f in a for f in t\)\) else 1\)\"")
REPAIRED = f"{TOOL} triage-part "


def parts(command: str) -> list[str]:
    """``command`` split at its top-level ``&&`` (one inside quotes stays)."""
    out, word, quote, i = [], "", "", 0
    while i < len(command):
        c = command[i]
        if quote:
            quote = "" if c == quote else quote
        elif c in "\"'":
            quote = c
        elif command.startswith("&&", i):
            out.append(word.strip())
            word, i = "", i + 2
            continue
        word += c
        i += 1
    return [*out, word.strip()]


def port_part(part: str) -> str:
    """One command of a check, as a command cmd.exe and sh both run."""
    if part.endswith(CARGO_PASSED):
        return f"{TOOL} ran -- {part[:-len(CARGO_PASSED)]}"
    found = CI_JOB.fullmatch(part)
    if found:
        return f"{TOOL} ci-job {found[1]} {found[2]} {found[3]}"
    found = TRIAGE_PART.fullmatch(part)
    if found:
        return f"{REPAIRED}{found[1]}"
    found = NO_USE.fullmatch(part)
    if found:
        return f'{TOOL} no-use "{found[1]}" {found[2]} --except {found[3]}'
    found = re.fullmatch(rf"(! )?grep -q ({WORD}) ({WORD})", part)
    if found:
        return f"{TOOL} {'lacks' if found[1] else 'has'} {found[3]} {found[2]}"
    found = re.fullmatch(rf"test -f ({WORD})", part)
    if found:
        return f"{TOOL} has {found[1]}"
    if part.startswith("python3 "):
        return "uv run python " + part[len("python3 "):]
    return part


def port(command: str) -> str:
    return " && ".join(port_part(p) for p in parts(command))


def not_portable(command: str) -> str | None:
    """Why Windows can't run ``command``, or None."""
    found = spawn._posix_construct(command)
    if found:
        return spawn._POSIX_ONLY[found]
    for part in parts(command):
        for piece in part.split("|"):
            first = (piece.split() or [""])[0]
            if first in POSIX_PROGRAMS:
                return f"starts `{first}`, which Windows doesn't have"
    return None


def passes(command: str, cwd: Path) -> bool:
    return subprocess.run(command, shell=True, cwd=cwd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                          stdin=subprocess.DEVNULL).returncode == 0


def plan(text: str) -> tuple[list[tuple[int, str, str]], list[tuple[int, str, str]]]:
    """(changes, problems) for a goal file's text: (line number, old check, new check or the reason)."""
    changes, problems = [], []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.startswith("check: "):
            continue
        old = line[len("check: "):]
        new = port(old)
        why = not_portable(new)
        if why:
            problems.append((number, old, why))
        elif new != old:
            changes.append((number, old, new))
    return changes, problems


def write(path: Path, before: str, after: str) -> Path:
    """Replace ``path`` with ``after`` unless it changed since it was read; the original is kept beside it."""
    if path.read_text(encoding="utf-8") != before:
        raise SystemExit(f"{path} changed while this ran: nothing written. Run it again.")
    kept = path.with_name(f"{path.name}.before-port-{time.strftime('%Y%m%d-%H%M%S')}")
    kept.write_text(before, encoding="utf-8")
    handle, temp = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(after)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise
    return kept


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("goal", type=Path)
    parser.add_argument("--verify", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--accept-repairs", action="store_true",
                        help="let a triage-part check that crashed before start passing")
    parser.add_argument("--cwd", type=Path, default=Path.cwd(), help="the checkout the checks run in")
    args = parser.parse_args(argv)

    before = args.goal.read_text(encoding="utf-8")
    changes, problems = plan(before)
    total = sum(line.startswith("check: ") for line in before.splitlines())
    print(f"{args.goal}: {total} checks, {len(changes)} to rewrite, {len(problems)} that no rule makes portable")
    for number, old, why in problems:
        print(f"  line {number}: {why}\n    {old}")
    shapes: dict[tuple[str, str], int] = {}
    for _, old, new in changes:
        shapes[(old, new)] = shapes.get((old, new), 0) + 1
    if not (args.verify or args.apply):
        for (old, new), count in shapes.items():
            print(f"\n  {count}x\n  - {old}\n  + {new}")
    if problems:
        print("Nothing written: fix the checks above by hand or add a rule.")
        return 1
    if not (args.verify or args.apply):
        return 0

    differ, repaired = [], 0
    for (old, new), count in shapes.items():
        was, now = passes(old, args.cwd), passes(new, args.cwd)
        # The one difference allowed, and only when asked for: a known-broken check that its repair makes pass.
        repair = args.accept_repairs and new.startswith(REPAIRED) and not was and now
        word = "REPAIRED" if repair else "same" if was == now else "DIFFERS"
        print(f"  {word} ({'pass' if was else 'fail'} -> {'pass' if now else 'fail'}): {new[:100]}")
        repaired += bool(repair)
        if was != now and not repair:
            differ.append((old, new))
    if differ:
        print(f"Nothing written: {len(differ)} rewritten check(s) give a different result here than the original."
              + ("" if args.accept_repairs else " --accept-repairs allows a broken triage-part check to start passing."))
        return 1
    if repaired:
        print(f"{repaired} check(s) that crashed (tests/windows_allowlist.txt is gone) now pass, as their part's status says.")
    if not args.apply:
        print("Every rewritten check gives the same result as its original. --apply writes them.")
        return 0

    lines = before.splitlines(keepends=True)
    for number, old, new in changes:
        ending = lines[number - 1][len(lines[number - 1].rstrip("\r\n")):]
        lines[number - 1] = f"check: {new}{ending}"
    after = "".join(lines)
    kept_lines = [line for line in after.splitlines() if not line.startswith("check: ")]
    if kept_lines != [line for line in before.splitlines() if not line.startswith("check: ")]:
        raise SystemExit("A line other than a check would change: nothing written.")
    kept = write(args.goal, before, after)
    digest = hashlib.sha256(after.encode()).hexdigest()[:12]
    print(f"Wrote {len(changes)} checks to {args.goal} ({digest}); the original is {kept}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
