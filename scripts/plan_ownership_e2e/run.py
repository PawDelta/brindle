#!/usr/bin/env python3
"""Run the plan-ownership end-to-end use cases on this machine and write a report.

    uv run python scripts/plan_ownership_e2e/run.py --only baseline-build --report /path/report.md
    uv run python scripts/plan_ownership_e2e/run.py --all --report /path/report.md

Starts DynamoDB Local (or, with --store memory, pawdelta-web's file-snapshot
MemoryStore, which is NOT valid for the final verification), the local Library
on it, five brindle installations (author, two teammates with edit access, one
with comment access, an org admin), each with its own account, home, tmux
server and checkout of a throwaway test repo, then runs the selected use cases
through the daemon routes the app calls. Everything it made is removed at the
end (--keep leaves the run dir for inspection; processes are stopped anyway).

PLAN_E2E_EMAIL is the base address the test people's plus-addresses are built
from (name+pe2e-author@host, ...); unset, a stand-in on a reserved domain is
used. See README.md.

Email: each run starts its own Mailpit (a local fake mail server) on two free
loopback ports, points the Library at it (BRINDLE_SMTP_HOST/PORT: plain SMTP,
no login, no secret) and stops it at the end; the cases' email checks read what
it received from its API. The `mailpit` program is used when on PATH, else
`docker run axllent/mailpit`, else the run is blocked. Mailpit and real
Workspace SMTP are exclusive: Mailpit wins, even when BRINDLE_SMTP_PASSWORD is
set, unless --real-smtp is given. To run Mailpit by hand and read the mail in
a browser:

    mailpit --smtp 127.0.0.1:1025 --listen 127.0.0.1:8025    # then open http://127.0.0.1:8025

    uv run python scripts/plan_ownership_e2e/run.py --list     # every case and its steps
"""

from __future__ import annotations

import argparse
import json
import os
import re
import signal
import subprocess
import sys
import time
import traceback
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from cases import CASES, Context, mail_lines  # noqa: E402
from common import BRINDLE_ROOT, Blocked, Failed, Gap, clean_env  # noqa: E402
from harness import Person, Run, claude_home  # noqa: E402

PEOPLE = [
    Person("author", role="owner", access="author"),
    Person("mate1", role="member", access="edit"),
    Person("mate2", role="member", access="edit2"),
    Person("commenter", role="member", access="comment"),
    Person("admin", role="admin", access="admin"),
]


# The report's verdicts. Only PASS is a pass: every other one starts with FAIL, so a reader (or a
# check grepping the report for FAIL) can't take a skipped, expected or not-valid case for a pass.
PASS = "PASS"
FAIL = "FAIL"
BLOCKED = "FAIL (blocked)"                       # something the case needs is missing; the row says what
EXPECTED = "FAIL (expected today)"               # the gap plan ownership closes (common.Gap); exits 0
XPASS = "PASS (remove the expected-fail mark)"   # that gap is closed now; exits 1 until the mark goes
NOT_VALID = "FAIL (passed on the memory store: not valid)"


def redact(text: str, base: str) -> str:
    """The report without the person's address or home folder: every address built from
    PLAN_E2E_EMAIL becomes <PLAN_E2E_EMAIL>, keeping its +tag (<PLAN_E2E_EMAIL>+pe2e-mate1),
    and the home folder becomes ~."""
    local, sep, host = base.partition("@")
    if sep and local and host:
        local = local.split("+", 1)[0]
        pattern = re.compile(re.escape(local) + r"(\+[^@\s<>`\"]*)?@" + re.escape(host), re.IGNORECASE)
        text = pattern.sub(lambda m: "<PLAN_E2E_EMAIL>" + (m.group(1) or ""), text)
    home = str(Path.home())
    return text.replace(os.path.realpath(home), "~").replace(home, "~")


STAND_IN = "pe2e@example.com"   # RFC 2606's reserved domain: nothing sent to it reaches anyone


def email_base() -> str:
    """PLAN_E2E_EMAIL, or a stand-in on a reserved domain when it is unset: the people's accounts,
    invites and the server's recorded mail work the same, but no message reaches an inbox to confirm."""
    return os.environ.get("PLAN_E2E_EMAIL", "").strip() or STAND_IN


def email_from_git() -> None:
    """Set PLAN_E2E_EMAIL in this run's environment from ``git config --global user.email``, so the
    address never passes through a command line, a file or a message (the report masks it)."""
    got = subprocess.run(["git", "config", "--global", "user.email"], env=clean_env(), capture_output=True, text=True)
    if got.returncode != 0 or "@" not in got.stdout:
        raise SystemExit("--email-from-git: git config --global user.email holds no address")
    os.environ["PLAN_E2E_EMAIL"] = got.stdout.strip()


def plus(base: str, name: str) -> str:
    local, sep, host = base.partition("@")
    if not sep or not local or not host:
        raise Blocked("PLAN_E2E_EMAIL must be an address like you@example.com")
    return f"{local.split('+', 1)[0]}+pe2e-{name}@{host}"


def default_web() -> Path:
    for var in ("PAWDELTA_WEB", "PLAN_E2E_WEB"):      # as check_no_stubs.py and the pytest reads them
        if os.environ.get(var):
            return Path(os.environ[var])
    got = subprocess.run(["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=str(BRINDLE_ROOT),
                         env=clean_env(), capture_output=True, text=True)
    main = Path(got.stdout.strip()).parent if got.returncode == 0 else BRINDLE_ROOT
    for up in (main.parent, main.parent.parent):
        if (up / "pawdelta-web" / "backend").is_dir():
            return up / "pawdelta-web"
    return main.parent / "pawdelta-web"


def commit(path: Path) -> str:
    got = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=str(path), env=clean_env(),
                         capture_output=True, text=True)
    dirty = subprocess.run(["git", "status", "--porcelain"], cwd=str(path), env=clean_env(),
                           capture_output=True, text=True).stdout.strip()
    return (got.stdout.strip() or "?") + ("+dirty" if dirty else "")


def cell(text: str) -> str:
    return " ".join(str(text).replace("|", "/").split())


def report(path: Path, rows: list[tuple], run: Run | None, store: str, code: tuple[str, str], leftovers: list[str],
           started: float, mail: list[str], base: str) -> None:
    """``code``: both repositories' commits as the run started, which is the code it loaded."""
    commits = f"brindle {code[0]}, pawdelta-web {code[1]}"
    valid = store == "dynamodb-local"
    lines = [
        "# Plan ownership: end-to-end report",
        "",
        f"- When: {time.strftime('%Y-%m-%d %H:%M:%S %Z', time.localtime(started))}, "
        f"{(time.time() - started) / 60:.1f} min",
        f"- Store: {store}" + ("" if valid else " — **NOT VALID for the final verification** (in-memory store, "
                                                 "not the real database)"),
        f"- Code: {commits}",
        "- Mail: " + ("Google Workspace SMTP (--real-smtp); the email checks read the server's mail log"
                      if run and run.real_smtp else
                      f"the run's own Mailpit ({run.mailpit.kind}); the email checks read what it received"
                      if run and run.mailpit and run.mailpit.kind else "-"),
        f"- Run dir: {run.dir if run else '-'} ({'kept' if run and run.keep else 'removed'})",
        f"- Claude config home used by workers: {claude_home()}",
        "",
        "| id | title | result | observed | duration | commit |",
        "|---|---|---|---|---|---|",
    ]
    lines += [f"| {cid} | {cell(title)} | {verdict} | {cell(seen)} | {secs / 60:.1f} min | {commits} |"
              for cid, title, verdict, seen, secs in rows]
    lines += ["", "## Email the server sent", ""]
    lines += [f"- {m}" for m in mail] or ["- none"]
    lines += ["", "## Clean-up", ""]
    lines += [f"- LEFT BEHIND: {x}" for x in leftovers] or ["- nothing left behind (run dir, processes, tmux servers, "
                                                            "Claude transcripts and .claude.json entries checked)"]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(redact("\n".join(lines) + "\n", base))
    # The same, as data, for merging several runs into one report (merge_reports.py).
    data = {"run": run.dir.name if run else None, "store": store, "brindle": code[0],
            "web": code[1], "started": started, "minutes": (time.time() - started) / 60,
            "rows": [{"id": cid, "title": title, "result": verdict, "observed": seen, "seconds": secs}
                     for cid, title, verdict, seen, secs in rows],
            "mail": mail, "mail_server": ("workspace" if run and run.real_smtp else
                                          "mailpit" if run and run.mailpit else None),
            "leftovers": leftovers}
    path.with_suffix(".json").write_text(redact(json.dumps(data, indent=1), base))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    pick = ap.add_mutually_exclusive_group(required=True)
    pick.add_argument("--all", action="store_true", help="every use case")
    pick.add_argument("--only", help="comma-separated use case ids")
    pick.add_argument("--list", action="store_true", help="list the use cases and exit")
    ap.add_argument("--report", type=Path, help="where to write the markdown report")
    ap.add_argument("--store", choices=("dynamodb-local", "memory"), default="dynamodb-local")
    ap.add_argument("--web", type=Path, default=default_web(),
                    help="the pawdelta-web checkout (PLAN_E2E_WEB; default: a pawdelta-web folder beside or "
                         "above brindle's main checkout)")
    ap.add_argument("--run-dir", type=Path, help="parent of the run dir (default ~/.cache/plan-ownership-e2e/runs)")
    ap.add_argument("--keep", action="store_true", help="keep the run dir afterwards")
    ap.add_argument("--email-from-git", action="store_true",
                    help="set PLAN_E2E_EMAIL from git config --global user.email")
    ap.add_argument("--real-smtp", action="store_true",
                    help="send through Google Workspace SMTP with the BRINDLE_SMTP_PASSWORD (and _USER, _LOGIN) in "
                         "the environment instead of the run's own Mailpit. The two are exclusive and Mailpit is the "
                         "default, even when those credentials are set; with this flag no Mailpit starts and the "
                         "email checks read the server's mail log, since no inbox can be read")
    args = ap.parse_args()
    if args.email_from_git:
        email_from_git()

    if args.list:
        for c in CASES:
            marks = [c.cost] + (["expected to fail today"] if c.expected_fail else []) + (
                [f"needs {', '.join(c.needs)}"] if c.needs else [])
            print(f"{c.id:28} {c.title}  ({'; '.join(marks)})")
            for n, line in enumerate(c.lines(), 1):
                print(f"    {n:2}. {line}")
        return 0
    if not args.report:
        ap.error("--report is required")
    wanted = [c.id for c in CASES] if args.all else [x.strip() for x in args.only.split(",") if x.strip()]
    unknown = sorted(set(wanted) - {c.id for c in CASES})
    if unknown:
        ap.error(f"unknown use cases {unknown}; --list shows them")
    selected = [c for c in CASES if c.id in wanted]
    web = args.web.expanduser().resolve()

    def interrupted(signum, _frame):
        raise KeyboardInterrupt(f"signal {signum}")       # unwinds through the finally below, which cleans up
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)

    started = time.time()
    code = (commit(BRINDLE_ROOT), commit(web))
    rows: list[tuple] = []
    run: Run | None = None
    leftovers: list[str] = []
    mail: list[str] = []
    try:
        base = email_base()
        if not (web / "backend" / "pro_api").is_dir():
            raise Blocked(f"no pawdelta-web checkout at {web} (pass --web or set PLAN_E2E_WEB)")
        people = [Person(p.name, p.role, p.access, plus(base, p.name)) for p in PEOPLE]
        run = Run(args.run_dir, web, people, args.store, keep=args.keep, real_smtp=args.real_smtp)
        print(f"run dir {run.dir}", flush=True)
        run.open()
        ctx = Context(run)
        done: set[str] = set()
        for case in selected:
            print(f"--- {case.id}: {case.title}", flush=True)
            if any(n not in done for n in case.needs):
                rows.append((case.id, case.title, BLOCKED, f"needs {', '.join(case.needs)} in the same run", 0.0))
                continue
            began = time.time()
            try:
                seen = case.execute(ctx)
                done.add(case.id)
                if args.store != "dynamodb-local":
                    verdict = NOT_VALID
                elif case.expected_fail:
                    verdict = XPASS
                else:
                    verdict = PASS
            except Gap as e:
                verdict, seen = (EXPECTED if case.expected_fail else FAIL), str(e)
            except Failed as e:
                verdict, seen = FAIL, str(e)
            except Blocked as e:
                verdict, seen = BLOCKED, str(e)
            except Exception as e:  # noqa: BLE001 - one broken case must not hide the rest
                traceback.print_exc()
                verdict, seen = FAIL, f"{type(e).__name__}: {e}"
            rows.append((case.id, case.title, verdict, seen, time.time() - began))
            print(redact(f"[{verdict}] {case.id} ({(time.time() - began) / 60:.1f} min): {seen}", email_base()),
                  flush=True)
        mail = mail_lines(run.server.mail(), run.server.seed.get("accounts", {}))
    except Blocked as e:
        rows += [(c.id, c.title, BLOCKED, f"set-up: {e}", 0.0) for c in selected if c.id not in {r[0] for r in rows}]
    except Exception as e:  # noqa: BLE001 - every unrun case fails with the set-up's reason
        traceback.print_exc()
        rows += [(c.id, c.title, FAIL, f"set-up: {type(e).__name__}: {e}", 0.0) for c in selected
                 if c.id not in {r[0] for r in rows}]
    except KeyboardInterrupt as e:
        rows += [(c.id, c.title, FAIL, f"interrupted ({e or 'Ctrl-C'})", 0.0) for c in selected
                 if c.id not in {r[0] for r in rows}]
    finally:
        if run is not None:
            try:
                if not mail and run.server and run.server.seed:
                    mail = mail_lines(run.server.mail(), run.server.seed.get("accounts", {}))
            except Exception:  # noqa: BLE001 - the report still gets written
                pass
            leftovers = run.close()
    report(args.report, rows, run, args.store, code, leftovers, started, mail, email_base())
    print(f"\nreport: {args.report}")
    for cid, _, verdict, seen, _secs in rows:
        print(redact(f"  {verdict:10} {cid}: {seen[:160]}", email_base()))
    # The exit status allows the expected gap; the report's rows still say FAIL for it (only PASS is a pass).
    ok = all(v in (PASS, EXPECTED) for _, _, v, _, _ in rows) and not leftovers
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
