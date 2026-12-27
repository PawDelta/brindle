#!/usr/bin/env python3
"""Team chat in a real browser over real daemons: the journey's screens, two people at once, no fake daemon.

scripts/team_chat_e2e.py runs two brindle daemons against the server repository's code without the app;
app/e2e/chat.e2e.ts drives the app's screens over the fake daemon. This joins them: for each browser engine
it starts the server's local backend and two daemons exactly as team_chat_e2e.py does (its ``Run``), serves
the app with Vite once per daemon (app/e2e/real/vite.config.ts), and runs the Playwright journey in
app/e2e/real/ (app/playwright.real.config.ts, separate from the fake daemon's suite). The owner and the member
each have a browser context on their own daemon, and every step is checked on the other person's screen.

    BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py
    ... --browser chromium          # one engine (default: chromium and webkit)
    ... --journey settings-off      # that journey's spec (app/e2e/real/journeys.json), not team-chat.real.ts
    ... --journey library-rules --part 3   # only that part of a spec that runs in parts
    ... --all                       # every spec in app/e2e/real/, and the coverage check
    ... --allow-known-findings      # a step marked with an open finding's id that fails is KNOWN
    ... --list                      # run nothing: each mock-screen use case, its journey, spec and steps
    ... --write-report              # also write its section into docs/design/team-chat/e2e-report.md
    ... --keep                      # keep the run's folder: server and daemon logs

What no screen does is done here, on request from the journey, through the same routes the e2e driver uses
(``Driver``, scripts/team_chat_journeys/, a module for each journey's own): a teammate's message or work request,
a decision recorded on the owner's machine for the Library, and an outside agent's work request. A failed or
skipped step, or a step missing from the run, makes the script exit non-zero.

A spec that needs a real session on the owner's machine (a hook's permission hold, a delivered note in its
terminal) names a script of tests/fixtures/scripted_claude/ in journeys.json's ``scripted_claude``, e.g.
``"scripted_claude": {"app/e2e/real/permission-card.real.ts": "permission"}``, and starts the session with
the driver's ``/claude-session``: its owner daemon then has its socket on and Claude Code replaced by
scripts/scripted_claude.py (scripts/team_chat_scripted_owner.py).

The journeys record bugs instead of fixing them (docs/design/team-chat/findings/README.md). A failed step
with no finding mark gets a draft finding in its journey's file, with its error, trace and log lines, and
its run folder is kept; a draft fails the run until it is triaged. A step whose title ends with an open
finding's id, ``(F-<journey>-<n>)``, is reported KNOWN when it fails, with ``--allow-known-findings`` only;
a marked step that passes is an error, so stale marks are found. ``--all`` also fails for each use case of
spec.md section 1 that names a mock-up screen (UC-80 aside) with no step in any spec.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import team_chat_e2e as tc  # noqa: E402
import team_chat_scripted_owner as scripted  # noqa: E402
from team_chat_journeys import Driver, checkout  # noqa: E402,F401

ROOT = tc.ROOT
APP = ROOT / "app"
REAL = APP / "e2e" / "real"                 # the specs, *.real.ts
CONFIG = "playwright.real.config.ts"
JOURNEY = "app/e2e/real/team-chat.real.ts"  # what runs without --all or --journey
JOURNEYS = REAL / "journeys.json"           # each mock-screen use case's journey, and specs run in parts
SPEC = tc.SPEC
FINDINGS = tc.DESIGN / "findings"
ENGINES = ("chromium", "webkit")
# --draft-findings: write a draft finding for each unmarked failure. Off by default, so a check run (a merge
# gate, a milestone check) never leaves the checkout dirty with drafts from failures under load.
DRAFTS = False
# UC-80: a system notification and the dock's number, not a page's. UC-70: the sidebar no longer suggests a
# channel (team_chat_e2e.py's REMOVED).
NOT_IN_BROWSER = ("UC-70", "UC-80")
# A spec's server settings beyond the run's own, by the spec's file name, and one part's by "<name>#<part>"
# on top: the board's Take it (UC-50) needs the server's plan ownership, off unless set (pawdelta-web's
# config.plan_ownership_on). Every part of library-rules runs at the server's own rate limits
# (F-library-rules-6, fixed). Both daemons, the driver and the agents share one address here (127.0.0.1), so
# its 120 signed-in calls a minute (`bearer_ip`) are everyone's: inbox-supervisors, settings-off and
# threads-attachments, which test no limit, run with five times them.
SERVER_ENV = {"library-rules.real.ts": {"BRINDLE_PLAN_OWNERSHIP": "1"},
              "plan-parts.real.ts": {"BRINDLE_PLAN_OWNERSHIP": "1", "BRINDLE_E2E_RATE_LIMIT_SCALE": "5"},
              **{spec: {"BRINDLE_E2E_RATE_LIMIT_SCALE": "5"}
                 for spec in ("inbox-supervisors.real.ts", "settings-off.real.ts", "threads-attachments.real.ts")}}
LOG_LINES = 30                              # of the server's and each daemon's log, in a draft finding
SECTION = "## Browser journey (real daemons)"
# A step's title: "<UC ids> [<mock-up screens>] <what is checked>" (spec.md section 1 names both).
TITLE = re.compile(r"^(?P<ucs>UC-\d+(?:, UC-\d+)*) \[(?P<screens>[^\]]+)\] (?P<what>.+)$")
# A known finding's mark, at the end of a step's title: "(F-<journey>-<n>)".
MARK = re.compile(r"\s*\((?P<id>F-(?P<journey>[a-z0-9]+(?:-[a-z0-9]+)*)-(?P<n>\d+))\)\s*$")
# A finding in findings/<journey>.md: its heading, and its fields, one bullet each.
ENTRY = re.compile(r"^## (F-[a-z0-9]+(?:-[a-z0-9]+)*-\d+)\b", re.M)
FIELD = re.compile(r"^- ([a-z][a-z ()/]*): (.*?)\s*$", re.M | re.I)
# What the journey found, stated beside the table (spec section 1: every difference, and why).
NOTES = [
    "**brindle, fixed.** Opening a thread asked the server for 200 replies a page, past the server's largest page "
    "(100): the server answered 422, so a reply another member posted never showed in the thread panel (UC-13). "
    "The thread read now asks for the server's page size "
    "(`tests/test_routes_chat.py::test_c1_a_posted_message_shows_once_a_reply_is_in_its_thread_and_search_finds_only_synced`).",
    "**Server, fixed.** A work request's `Message` came without `request`, which server.md gives it "
    "(`\"request\"?`): `message_view` did not copy the row's `req`. The app draws a request's card, with Accept "
    "and Reject, only from `request`, so the member saw the agent's request as a plain message (UC-31, UC-42). "
    "The server's `message_view` now carries it (server branch `fix/chat-message-request`).",
    "**A local run.** The server allows an address 120 signed-in calls a minute (`bearer_ip`). Every device "
    "here is 127.0.0.1, so this run counts that limit per caller (`team_chat_e2e.SERVER_LAUNCHER`), as separate "
    "devices' own addresses would; both people's screens together made about 235 calls in 40 seconds. And the "
    "whole journey at a machine's pace is more than one person's screens make in a minute (the owner's, about "
    "130 calls in 40 seconds), so it runs in two parts, steps 1-6 and 7-10, each against a server and daemons "
    "of its own, as the sections above do. Neither is a difference from the spec.",
    "**Not drawn by the spec.** A direct message's title is the other person's name on each screen, or "
    "\"Direct message\" until their name is read (`convTitle` in `sidebarPeople.tsx`); spec.md names no title "
    "for one.",
]


def _steps(report: dict) -> list[dict]:
    """Every test of Playwright's JSON report: its title, engine, status and first error."""
    found: list[dict] = []

    def walk(suite: dict) -> None:
        for spec in suite.get("specs", []):
            for test in spec.get("tests", []):
                results = test.get("results") or [{}]
                error = next((r.get("error") for r in results if r.get("error")), None) or {}
                message = re.sub(r"\x1b\[[0-9;]*m", "", error.get("message") or "").strip()
                trace = next((a.get("path") for r in results for a in r.get("attachments") or []
                              if a.get("name") == "trace" and a.get("path")), "")
                found.append({"title": spec.get("title", ""), "engine": test.get("projectName", ""),
                              "status": test.get("status", ""), "error": message, "trace": _rel(trace)})
        for inner in suite.get("suites", []):
            walk(inner)

    for suite in report.get("suites", []):
        walk(suite)
    return found


def _rel(path: str | Path) -> str:
    """``path`` from the checkout's root where it is under it, as the report and the findings name files."""
    if not path:
        return ""
    try:
        return Path(path).resolve().relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return str(path)


def _tails(work: Path) -> str:
    """The last LOG_LINES lines of the run's server log and of each daemon's."""
    out = []
    for name in ("server.log", *(f"daemon-{who}.log" for who in tc.USERS)):
        try:
            lines = (work / name).read_text(errors="replace").splitlines()[-LOG_LINES:]
        except OSError as e:
            lines = [f"(not read: {e})"]
        out.append("\n".join([f"==> {name} <==", *lines]))
    return "\n".join(out)


def _part(engine: str, spec: Path, part: str, keep: bool, script: str | None = None) -> tuple[list[dict], int, dict]:
    """One part of ``spec`` (its E2E_PART; "" for a spec that runs whole) in ``engine``, against a run of its
    own: its steps, runner exit code and Playwright report. A step that failed with no finding mark keeps the
    run's folder, and carries the folder and its logs' last lines for its draft finding. ``script``: the
    owner's Claude Code script (journeys.json's ``scripted_claude``), for a spec that starts a session."""
    env = {**SERVER_ENV.get(spec.name, {}), **SERVER_ENV.get(f"{spec.name}#{part}", {})}
    make = scripted.daemons(script, both=spec.name == "plan-parts.real.ts")
    with mock.patch.dict(os.environ, env), tc.Run(keep, per_caller=True, make=make) as run:
        for d in run.daemons.values():
            tc.wait_link_settled(d, "connect, subscribe and catch up")
        httpd = Driver(run).serve()
        try:
            with tempfile.TemporaryDirectory(prefix="team-chat-journey-") as tmp:
                report_file = Path(tmp) / "playwright.json"
                out = "-".join(x for x in (engine, spec.name.removesuffix(".real.ts"), part) if x)
                env = {**tc._child_env(), "PLAYWRIGHT_JSON_OUTPUT_NAME": str(report_file), "E2E_PART": part,
                       "E2E_ENGINE": out, "E2E_DRIVER": f"http://{tc.LOCAL}:{httpd.server_address[1]}"}
                for name, d in run.daemons.items():
                    env[f"E2E_{name.upper()}_DAEMON"] = f"http://{tc.LOCAL}:{d.port}"
                    env[f"E2E_{name.upper()}_TOKEN"] = d.token
                cmd = [shutil.which("npx") or "npx", "playwright", "test", "-c", CONFIG,
                       spec.relative_to(APP).as_posix(), f"--project={engine}", "--reporter=list,json"]
                child = subprocess.run(cmd, cwd=str(APP), env=env, check=False)
                try:
                    report = json.loads(report_file.read_text())
                except (OSError, ValueError) as e:
                    raise tc.Failed(f"no Playwright report (exit {child.returncode}): {e}") from e
                steps = _steps(report)
            failed = [s for s in steps if s["status"] == "unexpected" and not MARK.search(s["title"])]
            if failed:
                run.keep = True
                logs = _tails(run.work)
                for s in failed:
                    s.update(run=str(run.work), logs=logs)
            return steps, child.returncode, report
        finally:
            httpd.shutdown()


# -- the plan: journeys, steps, findings ----------------------------------------------------------


def load_plan(path: Path | None = None) -> dict:
    """app/e2e/real/journeys.json: each journey's spec and use cases, and the specs run in parts."""
    return json.loads((path or JOURNEYS).read_text(encoding="utf-8"))


def all_specs() -> list[Path]:
    """Every spec in app/e2e/real/."""
    return sorted(REAL.glob("*.real.ts"))


def _literals(source: str) -> list[str]:
    """The string literals of a TypeScript file, outside its comments: quoted strings, and template literals
    with no ``${...}`` in them, each unescaped."""
    found, i, n = [], 0, len(source)
    while i < n:
        if source.startswith("//", i):
            end = source.find("\n", i)
            i = n if end < 0 else end
        elif source.startswith("/*", i):
            end = source.find("*/", i + 2)
            i = n if end < 0 else end + 2
        elif source[i] in "\"'`":
            quote, j, chars, plain = source[i], i + 1, [], True
            while j < n and source[j] != quote and not (quote != "`" and source[j] == "\n"):
                if source[j] == "\\":
                    chars.append(source[j + 1:j + 2])
                    j += 2
                elif quote == "`" and source.startswith("${", j):
                    plain, depth, j = False, 1, j + 2
                    while j < n and depth:
                        depth += {"{": 1, "}": -1}.get(source[j], 0)
                        j += 1
                else:
                    chars.append(source[j])
                    j += 1
            if plain:
                found.append("".join(chars))
            i = j + 1
        else:
            i += 1
    return found


def spec_steps(spec: Path) -> list[str]:
    """The step titles of ``spec``, read statically: each string literal that is a step's title (TITLE)."""
    return [text for text in _literals(spec.read_text(encoding="utf-8")) if TITLE.match(text)]


def part_size(spec: Path, part: str) -> int:
    """How many steps part ``part`` of ``spec`` has, read statically: its ``step(<part>, ...)`` calls."""
    return len(re.findall(rf"^step\({re.escape(part)},", spec.read_text(encoding="utf-8"), re.M))


def screen_ucs(spec: Path | None = None) -> list[str]:
    """spec.md section 1's use cases whose entry names a mock-up screen (a name in backticks in its Screen
    column, drawn or "not drawn"), except NOT_IN_BROWSER."""
    text = (spec or SPEC).read_text(encoding="utf-8")
    section = text[text.index("## 1."):text.index("\n## 2.")]
    found = []
    for line in section.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 5 and re.fullmatch(r"UC-\d+", cells[0]) and "`" in cells[2] \
                and cells[0] not in NOT_IN_BROWSER:
            found.append(cells[0])
    return found


def plan_problems(plan: dict, ucs: list[str]) -> list[str]:
    """Where journeys.json and spec.md disagree: a use case with no journey or two, one that is not a
    mock-screen use case, a journey whose spec is missing."""
    problems, owner = [], {}
    for name, j in plan["journeys"].items():
        if not (ROOT / j["spec"]).exists():
            problems.append(f"{name}: its spec {j['spec']} is missing")
        for uc in j["ucs"]:
            if uc in owner:
                problems.append(f"{uc} is in two journeys: {owner[uc]} and {name}")
            owner[uc] = name
    problems += [f"{uc} names a mock-up screen but is in no journey" for uc in ucs if uc not in owner]
    problems += [f"{uc} is in {owner[uc]} but is not a use case that names a mock-up screen"
                 for uc in owner if uc not in ucs]
    return problems


def covering(specs: list[Path]) -> dict[str, list[tuple[str, str]]]:
    """Each use case named by a step: ``(spec, title)`` of every step that names it."""
    found: dict[str, list[tuple[str, str]]] = {}
    for spec in specs:
        for title in spec_steps(spec):
            for uc in TITLE.match(title)["ucs"].split(", "):
                found.setdefault(uc, []).append((_rel(spec), title))
    return found


def coverage_rows(plan: dict, specs: list[Path], ucs: list[str] | None = None) -> list[tuple[str, str, str]]:
    """The coverage check: a FAIL for each mock-screen use case with no step in any of ``specs``, and for
    each place journeys.json and spec.md disagree."""
    ucs = screen_ucs() if ucs is None else ucs
    steps = covering(specs)
    owner = {uc: (name, j["spec"]) for name, j in plan["journeys"].items() for uc in j["ucs"]}
    rows = [("FAIL", "coverage: journeys.json", p) for p in plan_problems(plan, ucs)]
    for uc in ucs:
        if uc not in steps:
            journey, spec = owner.get(uc, ("no journey", "no spec"))
            rows.append(("FAIL", f"coverage: {uc}", f"no step in any spec names it ({journey}, {spec})"))
    if not rows:
        rows.append(("PASS", "coverage", f"each of the {len(ucs)} mock-screen use cases has a step"))
    return rows


def step_journey(spec: Path, title: str, plan: dict) -> str | None:
    """The journey a step's findings go to: its spec's journey, or for a spec of no journey (team-chat.real.ts)
    the journey of the step's first use case."""
    for name, j in plan["journeys"].items():
        if j["spec"] == _rel(spec):
            return name
    m = TITLE.match(MARK.sub("", title))
    first = m["ucs"].split(", ")[0] if m else ""
    return next((name for name, j in plan["journeys"].items() if first in j["ucs"]), None)


def findings(journey: str) -> dict[str, dict[str, str]]:
    """findings/<journey>.md's entries: id to its fields (lower-case names), first value of each."""
    try:
        text = (FINDINGS / f"{journey}.md").read_text()
    except OSError:
        return {}
    heads = list(ENTRY.finditer(text))
    found: dict[str, dict[str, str]] = {}
    for i, head in enumerate(heads):
        body = text[head.end():heads[i + 1].start() if i + 1 < len(heads) else len(text)]
        fields: dict[str, str] = {}
        for f in FIELD.finditer(body):
            fields.setdefault(f.group(1).strip().lower(), f.group(2))
        found[head.group(1)] = fields
    return found


def draft(journey: str, step: dict, engine: str) -> tuple[str, bool]:
    """A draft finding for a failed step with no mark, appended to findings/<journey>.md: ``(id, written)``.
    A step that already has a draft or open entry for this browser gets no second one: its id, not written."""
    title = MARK.sub("", step["title"])
    entries = findings(journey)
    for fid, f in entries.items():
        if f.get("state") in ("draft", "open") and f.get("step") == title and f.get("browser") == engine:
            return fid, False
    fid = f"F-{journey}-{1 + max((int(e.rsplit('-', 1)[1]) for e in entries), default=0)}"
    m = TITLE.match(title)
    ucs, screens, what = (m["ucs"], m["screens"], m["what"]) if m else ("", "", title)
    error = step.get("error") or step.get("status", "")
    evidence = ", ".join(x for x in (step.get("trace") and f"trace {step['trace']}",
                                     step.get("run") and f"run folder {step['run']}") if x)
    entry = "\n".join([
        f"## {fid}: {what}",
        "",
        f"- UC: {ucs}",
        f"- journey: {journey}",
        f"- browser: {engine}",
        f"- step: {title}",
        f"- evidence: {evidence or 'none kept'}",
        "- suspected cause: (to fill in)",
        "- repo: (to fill in: brindle | pawdelta-web | both)",
        "- state: draft",
        "",
        "### Steps to reproduce",
        "",
        f"`BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py "
        f"--journey {journey} --browser {engine} --keep`: the step above.",
        "",
        "### Expected",
        "",
        f"(to fill in: what spec.md's {ucs or 'use case'} and mock.html's {screens or 'screen'} show)",
        "",
        "### Actual",
        "",
        "```text",
        error,
        "```",
        "",
        "### Log",
        "",
        "```text",
        step.get("logs") or "(no log kept)",
        "```",
        "",
    ])
    path = FINDINGS / f"{journey}.md"
    text = path.read_text() if path.exists() else f"# Findings: {journey}\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.rstrip("\n") + "\n\n" + entry)
    return fid, True


def judge(engine: str, spec: Path, steps: list[dict], expected: int, allow_known: bool,
          plan: dict) -> list[tuple[str, str, str]]:
    """``(outcome, step, detail)`` for each step of one engine's run of ``spec``, and a FAIL when fewer
    than its ``expected`` steps ran. A marked step that fails is KNOWN, given --allow-known-findings and its
    finding open; a marked step that passes is a FAIL (a stale mark). A failed step with no mark is a FAIL,
    and gets a draft finding."""
    results: list[tuple[str, str, str]] = []
    for s in steps:
        title, status = s["title"], s["status"]
        first = s["error"].splitlines()[0] if s.get("error") else ""
        failed = status + (f": {first}" if first else "")
        mark = MARK.search(title)
        if mark:
            fid, journey = mark["id"], mark["journey"]
            state = findings(journey).get(fid, {}).get("state")
            if not allow_known:
                outcome, detail = "FAIL", f"marked {fid}: a known finding's mark needs --allow-known-findings"
            elif state != "open":
                outcome, detail = "FAIL", (f"marked {fid}, which findings/{journey}.md does not have as "
                                           f"state: open ({state or 'no entry'})")
            elif status == "expected":
                outcome, detail = "FAIL", f"marked {fid} but passed: set its state: fixed and take the mark off"
            elif status == "unexpected":
                outcome, detail = "KNOWN", f"{fid}: {failed}"
            else:
                outcome, detail = "FAIL", failed
        elif status == "expected":
            outcome, detail = "PASS", "passed"
        else:
            outcome, detail = "FAIL", failed
            journey = step_journey(spec, title, plan) if status == "unexpected" else None
            if journey and DRAFTS:
                fid, written = draft(journey, s, engine)
                detail += f"; {'drafted' if written else 'already'} {fid} in findings/{journey}.md"
            elif journey:
                detail += f"; rerun with --draft-findings to draft it in findings/{journey}.md"
        results.append((outcome, f"{engine}: {title}", detail))
    if len(steps) < expected:
        results.append(("FAIL", f"{engine}: {_rel(spec)}", f"{len(steps)} of its {expected} steps ran"))
    return results


def draft_rows(journeys: set[str]) -> list[tuple[str, str, str]]:
    """A FAIL for each draft finding of ``journeys``: a draft fails the run until it is triaged."""
    return [("FAIL", f"findings: {fid}", f"a draft in findings/{journey}.md: set state: open with expected, "
             "suspected cause and repo, or delete it if the step was wrong")
            for journey in sorted(journeys) for fid, f in findings(journey).items() if f.get("state") == "draft"]


def _runner_failed(code: int, data: dict, rows: list[tuple[str, str, str]]) -> bool:
    """Only this part's open findings can explain an ordinary test-failure exit."""
    stats = data.get("stats", {})
    if data.get("errors") or stats.get("skipped") or stats.get("flaky"):
        return True
    known = sum(outcome == "KNOWN" for outcome, _, _ in rows)
    passed = sum(outcome == "PASS" for outcome, _, _ in rows)
    if stats.get("unexpected", 0) != known or stats.get("expected", passed) != passed:
        return True
    return code != 0 and not (code == 1 and known > 0 and passed + known == len(rows))


def journey(engine: str, spec: Path, keep: bool, allow_known: bool, plan: dict,
            only: str | None = None) -> list[tuple[str, str, str]]:
    """One engine's run of ``spec``, each of its parts (journeys.json's ``parts``; one if none) against a
    run of its own (server, store, daemons, ports): ``(outcome, step, detail)`` per step, as ``judge`` says.
    ``only``: run that part alone, and expect its steps. A spec with no steps yet starts nothing.

    The server allows an address 120 signed-in calls a minute (``bearer_ip``). Here every device is
    127.0.0.1, so the server counts that limit per caller (team_chat_e2e.SERVER_LAUNCHER), as separate
    devices' own addresses would. And a whole journey at a machine's pace can be more than a person's screens
    make in a minute (team-chat.real.ts's owner, about 130 calls in 40 seconds), so such a spec runs in
    parts, as team_chat_e2e.py runs each section against a server of its own."""
    expected = len(spec_steps(spec))
    if not expected:
        return []
    parts = plan.get("parts", {}).get(_rel(spec), [""])
    if only:
        parts, expected = [only], part_size(spec, only)
    results: list[tuple[str, str, str]] = []
    ran = 0
    for part in parts:
        try:
            steps, code, data = _part(engine, spec, part, keep, plan.get("scripted_claude", {}).get(_rel(spec)))
        except tc.Failed as e:
            results.append(("FAIL", f"{engine}: {_rel(spec)} part {part or 'whole'} setup", str(e)))
            continue
        ran += len(steps)
        rows = judge(engine, spec, steps, part_size(spec, part) if part else expected, allow_known, plan)
        results.extend(rows)
        if _runner_failed(code, data, rows):
            results.append(("FAIL", f"{engine}: {_rel(spec)} part {part or 'whole'}",
                            f"Playwright exit {code}, stats {data.get('stats', {})}, report errors: {bool(data.get('errors'))}"))
    if ran < expected and not any(outcome == "FAIL" for outcome, _, _ in results):
        results.append(("FAIL", f"{engine}: {_rel(spec)}", f"{ran} of its {expected} steps ran"))
    return results


def listing(plan: dict, specs: list[Path], allow_known: bool) -> int:
    """--list: each mock-screen use case with its journey, spec and the specs whose steps name it; each
    known mark and its finding's state; the specs a run would start. Non-zero when journeys.json and
    spec.md disagree."""
    ucs = screen_ucs()
    steps = covering(all_specs())
    owner = {uc: (name, j["spec"]) for name, j in plan["journeys"].items() for uc in j["ucs"]}
    print(f"{len(ucs)} use cases name a mock-up screen ({', '.join(NOT_IN_BROWSER)} aside):")
    for uc in ucs:
        name, spec = owner.get(uc, ("NO JOURNEY", "-"))
        per_spec = Counter(Path(where).name for where, _ in steps.get(uc, []))
        where = ", ".join(f"{s} ({n} step{'' if n == 1 else 's'})"
                          for s, n in sorted(per_spec.items())) or "no step yet"
        print(f"  {uc:<6}  {name:<20}  {spec:<44}  {where}")
    marks = [(s, MARK.search(t)) for s in all_specs() for t in spec_steps(s) if MARK.search(t)]
    if marks:
        print("Known marks:")
    for s, m in marks:
        state = findings(m["journey"]).get(m["id"], {}).get("state") or "no entry"
        print(f"  {m['id']:<28}  {s.name:<32}  {state}" + ("" if allow_known else "  (needs --allow-known-findings)"))
    print("A run starts: " + ", ".join(f"{_rel(s)} ({len(spec_steps(s))} steps)" for s in specs))
    problems = plan_problems(plan, ucs)
    for p in problems:
        print(f"ERROR {p}")
    return 1 if problems else 0


def write_report(results: list[tuple[str, str, str]]) -> None:
    """The "Browser journey (real daemons)" section of e2e-report.md, in place of the one there, if any."""
    import datetime

    rows = []
    for outcome, name, detail in results:
        engine, _, title = name.partition(": ")
        m = TITLE.match(title)
        ucs, screens, what = (m["ucs"], m["screens"], m["what"]) if m else ("", "", title)
        rows.append(f"| {outcome} | {engine} | {ucs} | {screens} | {what.replace('|', '/')} | {detail.replace('|', '/')} |")
    passed = sum(1 for o, _, _ in results if o == "PASS")
    known = sum(1 for o, _, _ in results if o == "KNOWN")
    section = "\n".join([
        SECTION,
        "",
        f"The journey's screens in a real browser, over two real daemons and the server's code (`{JOURNEY}`, "
        f"run by `scripts/team_chat_browser_journey.py`, config `app/{CONFIG}`): no fake daemon. Each engine's "
        "two parts run against a server and two daemons of their own; the owner and the member each have a browser context on their "
        "own daemon, and each step is checked on the other person's screen. Each step names its use cases and the "
        "mock-up screens (spec.md section 1).",
        "",
        f"- Run on {datetime.date.today().isoformat()}; brindle at `{tc._commit(tc.ROOT)}`, the server at "
        f"`{tc._commit(tc.server_repo())}`. {passed} of {len(results)} steps passed"
        + (f", {known} failed on known findings (docs/design/team-chat/findings/)." if known else "."),
        "- Reproduce: `BRINDLE_SERVER_REPO=<the server repository> uv run python scripts/team_chat_browser_journey.py "
        "--write-report`.",
        "",
        "| Result | Engine | UC | Screens | Step | Detail |",
        "|---|---|---|---|---|---|",
        *rows,
        "",
        "### What the run found",
        "",
        *[f"- {note}" for note in NOTES],
        "",
    ])
    text = tc.REPORT.read_text() if tc.REPORT.exists() else ""
    start = text.find(SECTION)
    if start < 0:
        text = text.rstrip("\n") + "\n\n" + section
    else:
        after = text.find("\n## ", start + len(SECTION))
        text = text[:start] + section + (text[after + 1:] if after >= 0 else "")
    tc.REPORT.write_text(text)


def report(results: list[tuple[str, str, str]]) -> int:
    """Print each result; non-zero when any is neither PASS nor KNOWN, or there are none."""
    for outcome, name, detail in results:
        print(f"{outcome} {name}" + (f": {detail}" if detail else ""))
    failed = [r for r in results if r[0] not in ("PASS", "KNOWN")]
    known = sum(1 for r in results if r[0] == "KNOWN")
    print(f"{len(results) - len(failed) - known} passed, {known} known, {len(failed)} failed")
    return 1 if failed or not results else 0


def main(argv: list[str] | None = None) -> int:
    plan = load_plan()
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--browser", choices=ENGINES, action="append", help="this engine only (repeatable)")
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--all", action="store_true", help="every spec in app/e2e/real/, and the coverage check")
    which.add_argument("--journey", choices=sorted(plan["journeys"]), action="append",
                       help="this journey's spec (repeatable; default: team-chat.real.ts)")
    parser.add_argument("--part", metavar="N",
                        help="with one --journey split into parts (journeys.json's parts): run only part N")
    parser.add_argument("--allow-known-findings", action="store_true",
                        help="a step marked with an open finding's id that fails is KNOWN, not a failure")
    parser.add_argument("--list", action="store_true",
                        help="run nothing: each mock-screen use case with its journey, spec and steps")
    parser.add_argument("--keep", action="store_true", help="keep each run's folder and logs")
    parser.add_argument("--write-report", action="store_true",
                        help=f"write the '{SECTION[3:]}' section of the local Team Chat report")
    parser.add_argument("--draft-findings", action="store_true",
                        help="write a draft finding for each unmarked failure (a worker's run, never a check)")
    args = parser.parse_args(argv)
    if not SPEC.is_file():
        parser.error(f"spec.md is missing at {SPEC}; set BRINDLE_TEAM_CHAT_DESIGN_DIR")
    global DRAFTS
    DRAFTS = args.draft_findings
    if args.all:
        specs = all_specs()
    elif args.journey:
        specs = [ROOT / plan["journeys"][name]["spec"] for name in args.journey]
    else:
        specs = [ROOT / JOURNEY]
    if args.part is not None:
        if len(args.journey or []) != 1:
            parser.error("--part needs one --journey")
        parts = plan.get("parts", {}).get(_rel(specs[0]), [])
        if args.part not in parts:
            parser.error(f"--journey {args.journey[0]} has no part {args.part} "
                         f"(its parts: {', '.join(parts) or 'none, it runs whole'})")
    if args.list:
        return listing(plan, specs, args.allow_known_findings)
    repo = tc.server_repo()
    if not (repo / "scripts" / "brindle_local_backend.py").exists():
        print(f"the server repository is not at {repo}: set BRINDLE_SERVER_REPO", file=sys.stderr)
        return 1
    results: list[tuple[str, str, str]] = []
    for engine in args.browser or ENGINES:
        for spec in specs:
            results += journey(engine, spec, args.keep, args.allow_known_findings, plan, args.part)
    if args.all:
        results += coverage_rows(plan, specs)
    touched = set(plan["journeys"]) if args.all else {
        j for spec in specs for title in spec_steps(spec) if (j := step_journey(spec, title, plan))}
    results += draft_rows(touched)
    if args.write_report:
        write_report(results)
    return report(results)


if __name__ == "__main__":
    raise SystemExit(main())
