#!/usr/bin/env python3
"""Merge the JSON results of several isolated runs (run.py writes report.json beside each report)
into one report.

    uv run python scripts/plan_ownership_e2e/merge_reports.py OUT.md RUN1.json RUN2.json ... \
        [--how "how it was run"] [--notes NOTES.md]

A case run more than once (a failure re-run alone) is reported from its last run, by that run's start
time; every earlier attempt is listed under "Earlier attempts" with its result and what it saw. The
JSON is already masked (run.py masks every address built from PLAN_E2E_EMAIL and the home folder).
"""

from __future__ import annotations

import argparse
import json
import re
import time
from pathlib import Path

# What cases.covered_by observes: "not shown end to end: <step> (<why>); covered by <test>, <test>"
# (runs before it said "not interrupted end to end").
END_TO_END_GAP = re.compile(r"not (?:interrupted|shown) end to end: (.*?); covered by (.*?)(?:; |$)")


STORES = {"dynamodb-local": "DynamoDB Local", "memory": "the in-memory store"}   # run.py --store, as the report names it


def cell(text: str) -> str:
    return " ".join(str(text).replace("|", "/").split())


def uc_key(cid: str) -> tuple[int, str]:
    m = re.match(r"uc(\d+)", cid)
    return (int(m.group(1)), cid) if m else (0, cid)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("out", type=Path)
    ap.add_argument("runs", type=Path, nargs="+")
    ap.add_argument("--how", default="", help="a paragraph saying how the runs were made")
    ap.add_argument("--notes", type=Path, help="markdown appended under 'Notes'")
    args = ap.parse_args()

    runs = sorted((json.loads(p.read_text()) for p in args.runs), key=lambda r: r["started"])
    latest: dict[str, tuple[dict, dict]] = {}
    earlier: list[tuple[dict, dict]] = []
    for run in runs:
        for row in run["rows"]:
            if row["id"] in latest:
                earlier.append(latest[row["id"]])
            latest[row["id"]] = (row, run)

    ucs = sorted((cid for cid in latest if re.match(r"uc\d+", cid)), key=uc_key)
    setup = [cid for cid in latest if cid not in ucs]
    commits = sorted({(r["brindle"], r["web"]) for r in runs})
    first = time.localtime(runs[0]["started"])
    lines = [
        "# Plan ownership: end-to-end report",
        "",
        f"- Date: {time.strftime('%Y-%m-%d', first)} (first run started {time.strftime('%H:%M %Z', first)})",
        "- Commits: " + "; ".join(f"brindle {b}, pawdelta-web {w}" for b, w in commits),
        f"- Store: {', '.join(sorted({r['store'] for r in runs}))}",
        f"- Runs: {', '.join(r['run'] or '?' for r in runs)}",
        "",
        "## How it was run",
        "",
        args.how or "-",
        "",
        "## Use cases",
        "",
        "| id | title | result | run | duration |",
        "|---|---|---|---|---|",
    ]
    for cid in ucs:
        row, run = latest[cid]
        lines.append(f"| {cid} | {cell(row['title'])} | {row['result']} | {run['run']} | "
                     f"{row['seconds'] / 60:.1f} min |")
    if setup:
        lines += ["", "## Set-up cases", "", "| case | title | result | run | duration |", "|---|---|---|---|---|"]
        for cid in setup:
            row, run = latest[cid]
            lines.append(f"| {cid} | {cell(row['title'])} | {row['result']} | {run['run']} | "
                         f"{row['seconds'] / 60:.1f} min |")

    lines += ["", "## Not shown end to end, and the unit tests that cover it", ""]
    gaps = []
    for cid in ucs:
        for step, tests in END_TO_END_GAP.findall(latest[cid][0]["observed"]):
            gaps.append(f"- **{cid}**: {cell(step)}. Covered by: {', '.join(f'`{t}`' for t in tests.split(', '))}")
    lines += gaps or ["- none"]
    stores = " or ".join(sorted({STORES.get(r["store"], r["store"]) for r in runs}))
    lines += ["", f"Every other step of every case ran against the run's real processes (Library on {stores}, "
              "five brindle daemons, and for the `workers` cases real Claude supervisors and workers)."]

    lines += ["", "## What each case observed", ""]
    for cid in ucs + setup:
        row, run = latest[cid]
        lines.append(f"- **{cid}** ({row['result']}, {run['run']}): {cell(row['observed'])}")

    if earlier:
        lines += ["", "## Earlier attempts", ""]
        for row, run in earlier:
            lines.append(f"- **{row['id']}** in {run['run']}: {row['result']}: {cell(row['observed'])}")

    lines += ["", "## Email", ""]
    mail = [(run["run"], m) for run in runs for m in run["mail"]]
    delivered = [m for _, m in mail if "delivered to the run's Mailpit" in m]
    unsent = [m for _, m in mail if "(not sent" in m]
    on_mailpit = [r["run"] for r in runs if r.get("mail_server") == "mailpit"]
    lines.append(f"{len(mail)} send attempt(s) recorded by the local Library's mail log: {len(delivered)} "
                 "delivered to a local mail server (Mailpit), each run's own, whose API the cases' email checks "
                 f"read (recipient, subject, count); {len(unsent)} not sent (no mail server configured).")
    if on_mailpit:
        lines += ["", f"Runs on Mailpit: {', '.join(on_mailpit)}."]
    workspace = [r["run"] for r in runs if r.get("mail_server") == "workspace"]
    lines.append("")
    if workspace:
        lines.append(f"Runs through Google Workspace SMTP (--real-smtp): {', '.join(workspace)}; each message's "
                     "Gmail search is below, and arrival in the inbox is the person's to confirm.")
    else:
        lines.append("Not verified: delivery through the production mail provider (Google Workspace SMTP, its login "
                     "and TLS), and arrival in a real inbox.")
    lines.append("")
    lines += [f"- {run}: {m}" for run, m in mail] or ["- none"]

    lines += ["", "## Consistency checker", ""]
    if "uc38-consistency" in latest:
        row, run = latest["uc38-consistency"]
        lines.append(f"{row['result']} ({run['run']}): {cell(row['observed'])}")
    else:
        lines.append("not run")

    lines += ["", "## Clean-up", "", "What each run's own check found as it closed (run dir, processes, tmux servers, "
              "Claude transcripts and .claude.json entries); a run kept with --keep is checked by cleanup.py instead, "
              "and anything found later is in the notes.", ""]
    for run in runs:
        left = run["leftovers"]
        lines.append(f"- {run['run']}: " + ("LEFT BEHIND: " + "; ".join(left) if left else "nothing found"))
    if args.notes:
        lines += ["", "## Notes", "", args.notes.read_text().strip()]
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text("\n".join(lines) + "\n")
    print(f"{args.out}: {len(ucs)} use cases, {sum(latest[c][0]['result'] == 'PASS' for c in ucs)} PASS")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
