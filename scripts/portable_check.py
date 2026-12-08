"""Small checks a milestone can name on any platform, in place of grep, test,
xargs and shell pipes: brindle runs checks under cmd.exe on Windows, which has
none of them. Each exits 0 when the check holds and 1 when it doesn't.

    portable_check.py has FILE [TEXT...]      FILE exists and holds every TEXT
    portable_check.py lacks FILE TEXT...      FILE holds none of the TEXTs
    portable_check.py ran -- COMMAND...       COMMAND's output reports at least one passed test
    portable_check.py ci-job WORKFLOW BRANCH JOB   the branch's latest run of WORKFLOW passed JOB
    portable_check.py no-use REGEX DIR [--except NAME]   no .py line under DIR matches REGEX
    portable_check.py triage-part N           part N of scripts/windows/suite-triage.json is done
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

PASSED = re.compile(r"test result: ok\. [1-9][0-9]* passed")   # cargo test's line for a run that ran something


def read(path: str) -> str | None:
    try:
        return Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def has(path: str, texts: list[str]) -> bool:
    text = read(path)
    return text is not None and all(t in text for t in texts)


def lacks(path: str, texts: list[str]) -> bool:
    """A file that can't be read holds nothing, as ``! grep -q`` has it."""
    text = read(path) or ""
    return not any(t in text for t in texts)


def ran(command: list[str]) -> bool:
    done = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                          encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    sys.stdout.write(done.stdout[-4000:])
    return bool(PASSED.search(done.stdout))


def gh_json(*args: str):
    done = subprocess.run(["gh", *args], capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL)
    if done.returncode:
        sys.stderr.write(done.stderr)
        return None
    return json.loads(done.stdout or "null")


def ci_job(workflow: str, branch: str, job: str) -> bool:
    """Unknown (gh failed, no run, no such job) is not a pass."""
    runs = gh_json("run", "list", "--workflow", workflow, "--branch", branch, "--limit", "1", "--json", "databaseId")
    if not runs:
        return False
    view = gh_json("run", "view", str(runs[0]["databaseId"]), "--json", "jobs")
    found = [j.get("conclusion") for j in (view or {}).get("jobs", []) if j.get("name") == job]
    return bool(found) and found[0] == "success"


def no_use(pattern: str, folder: str, skip: str | None) -> bool:
    wanted, clean = re.compile(pattern), True
    for path in sorted(Path(folder).rglob("*.py")):
        if path.name == skip:
            continue
        for number, line in enumerate((read(str(path)) or "").splitlines(), 1):
            if wanted.search(line):
                print(f"{path}:{number}:{line.strip()}")
                clean = False
    return clean


def triage_part(order: str, triage: str = "scripts/windows/suite-triage.json",
                allowlist: str = "tests/windows_allowlist.txt") -> bool:
    """Part ``order`` of the Windows suite triage is done: marked so, or every
    test file it names is on the allowlist (a file that is gone lists none)."""
    parts = [p for p in json.loads(read(triage) or "{}").get("fix_split", []) if str(p.get("order")) == order]
    if not parts:
        return False
    if parts[0].get("status") == "done":
        return True
    allowed = {line.strip() for line in (read(allowlist) or "").splitlines()}
    files = parts[0].get("test_files") or []
    return bool(files) and all(f in allowed for f in files)


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(__doc__)
        return 2
    kind, rest = argv[0], argv[1:]
    if kind == "has":
        ok = has(rest[0], rest[1:])
    elif kind == "lacks" and len(rest) >= 2:
        ok = lacks(rest[0], rest[1:])
    elif kind == "ran" and rest[0] == "--" and len(rest) >= 2:
        ok = ran(rest[1:])
    elif kind == "triage-part" and len(rest) == 1:
        ok = triage_part(rest[0])
    elif kind == "ci-job" and len(rest) == 3:
        ok = ci_job(*rest)
    elif kind == "no-use" and len(rest) in (2, 4) and (len(rest) == 2 or rest[2] == "--except"):
        ok = no_use(rest[0], rest[1], rest[3] if len(rest) == 4 else None)
    else:
        print(__doc__)
        return 2
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
