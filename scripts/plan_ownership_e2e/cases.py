"""The use cases. Each is a function of the open run that returns what it observed,
raises Failed (with what it saw instead), or Blocked (with what it needs).

A case marked ``expected_fail`` checks behaviour the plan-ownership feature
adds: today it must fail with ``Gap`` (that gap and nothing else), and the
report says ``FAIL (expected today)``. When the feature lands it passes, and
the report shows ``PASS (remove the expected-fail mark)`` until the mark goes.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass
from typing import Callable

from common import Blocked, Failed, Gap, until
from driver import View
from harness import Run

PLAN_WAIT = 15 * 60.0        # the supervisor writing the plan and queuing its split
BUILD_WAIT = 45 * 60.0       # real workers editing, the pipeline reviewing and merging both
LOOK = 10.0                  # seconds between looks during long waits

PLAN_TITLE = "E2E: mark both notes done"
SPLIT = [
    {"id": "w1", "title": "Mark note one done", "file": "notes/one.txt", "before": "one: todo", "after": "one: done"},
    {"id": "w2", "title": "Mark note two done", "file": "notes/two.txt", "before": "two: todo", "after": "two: done"},
]


@dataclass
class Case:
    id: str
    title: str
    run: Callable[["Context"], str]
    expected_fail: bool = False
    needs: tuple[str, ...] = ()        # the case ids whose state this one reads


class Context:
    """The open run plus what earlier cases left for later ones."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.state: dict = {}

    def view(self, name: str) -> View:
        return View(self.run.installs[name], self.run.server)

    def person(self, access: str) -> str:
        return next(p.name for p in self.run.people if p.access == access)

    def rows(self, name: str, sql: str, args: tuple = ()) -> list[dict]:
        """Read-only look at one test installation's database (in the run dir), for ids no route lists."""
        path = self.run.installs[name].home / "brindle.db"
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        finally:
            con.close()


# -- set-up facts ---------------------------------------------------------------------------------


def plus_address(ctx: Context) -> str:
    """Account creation with a '+' address: the sign-up form's validator, the
    invite to that address, and its acceptance by the account it names."""
    plus = ctx.run.server.seed["plus_address"]
    bad = [n for n, p in plus.items() if not p.get("sign_up_form_accepts")]
    lost = [n for n, p in plus.items() if p.get("stored_email") not in (None, p["email"])]
    joined = [n for n, p in plus.items() if p.get("invite_accepted")]
    if bad or lost:
        raise Failed(f"sign-up form refused {bad}; stored address changed for {lost}")
    return (f"{len(plus)} plus-addresses accepted by own_sign_in.clean_email; "
            f"{len(joined)} invited by plus-address and joined the team org with the address unchanged")


def side_by_side(ctx: Context) -> str:
    """The installations share no state: distinct homes, ports, tmux servers and
    daemons, and each one signed in as its own account."""
    installs = list(ctx.run.installs.values())
    ports = {i.port for i in installs}
    sockets = {i.tmux_socket for i in installs}
    homes = {str(i.home) for i in installs}
    pids = {i.proc.pid for i in installs if i.proc}
    if not (len(ports) == len(sockets) == len(homes) == len(pids) == len(installs)):
        raise Failed(f"shared ports/sockets/homes/daemons: {ports} {sockets} {homes} {pids}")
    for i in installs:
        who = json.dumps(i.call("GET", "/account"))
        if ctx.run.server.account(i.person.name)["sub"] not in who and i.person.email not in who:
            raise Failed(f"{i.person.name}'s daemon is signed in as someone else: {who[:300]}")
    return f"{len(installs)} daemons on ports {sorted(ports)}, each with its own home, tmux server and account"


# -- the baseline flow that works today -----------------------------------------------------------


def _prompt() -> str:
    sections = [
        {"id": "context", "title": "Context", "markdown": "Two notes in this test repo still say todo."},
        {"id": "goals", "title": "Goals", "markdown": "Both notes say done."},
        {"id": "proposed-design", "title": "Proposed design",
         "markdown": "Edit each note in its own task: notes/one.txt and notes/two.txt."},
        {"id": "risks", "title": "Risks", "markdown": "None: two one-line text edits."},
        {"id": "rollout", "title": "Rollout", "markdown": "Merge both tasks."},
        {"id": "open-questions", "title": "Open questions", "markdown": "None."},
    ]
    split = [{"id": w["id"], "title": w["title"], "files": [w["file"]],
              "test": f"grep -qx '{w['after']}' {w['file']}"} for w in SPLIT]
    assigns = "\n".join(
        f"   - plan_worker \"<plan id>:{w['id']}\", agent_profile \"dev.claude-haiku\", weight \"light\", "
        f"files [\"{w['file']}\"], branch \"e2e/{w['id']}\", done_when \"grep -qx '{w['after']}' {w['file']} "
        f"and the change is committed\", task \"In {w['file']}, replace the line `{w['before']}` with "
        f"`{w['after']}`. Change nothing else. Commit it, then report.\""
        for w in SPLIT)
    return (
        "Please make me a planning doc. This session is an automated end-to-end test of brindle's plan "
        "flow: do exactly these steps and nothing else.\n"
        f"1. Call propose_plan with title \"{PLAN_TITLE}\", markdown \"# {PLAN_TITLE}\\n\\nTwo one-line edits "
        f"in the test repo.\", sections {json.dumps(sections)} and split {json.dumps(split)}. "
        "Leave decisions empty.\n"
        "2. Then call assign once per split worker, with the plan id step 1 returned:\n"
        f"{assigns}\n"
        # Worded so brindle's cancel detector (visual_offers._cancels) reads no clause as calling the plan
        # off: a bare "stop" or "don't build the plan" would take back the plan request above.
        "3. After that, wait for messages. I approve, share and build the plan in the app myself, and "
        "brindle's pipeline reviews and merges the workers' branches, so leave those to us and start no other "
        "work. If a message only tells you something, a one-line acknowledgement is enough.")


def _runs_checkout_code(inst) -> str:
    """The installation's agents run this checkout's brindle: their MCP server and hooks name
    the harness's interpreter, never an installed brindle (harness.checkout_path)."""
    import subprocess
    import sys

    got = subprocess.run(["ps", "-axo", "command=", "-ww"], capture_output=True, text=True)
    agents = [line for line in got.stdout.splitlines() if "--mcp-config" in line and str(inst.home) in line]
    if not agents:
        raise Failed(f"no agent CLI of {inst.person.name}'s is running to check")
    foreign = [line for line in agents if inst.python not in line]
    if foreign:
        raise Failed(f"{len(foreign)} agent(s) run another brindle, not this checkout's: {foreign[0][:300]}")
    return f"{len(agents)} agent CLI(s) run this checkout's brindle ({sys.executable if inst.python == sys.executable else inst.python})"


def baseline_build(ctx: Context) -> str:
    """The author's supervisor proposes a 2-task plan; the author shares it to the
    org and asks for approval; a teammate signs it off; the author builds it;
    real workers build and merge both tasks; the author's board shows Building
    then Shipped, and the teammate's board shows the plan Approved."""
    author, mate = ctx.person("author"), ctx.person("edit")
    a, m = ctx.run.installs[author], ctx.run.installs[mate]
    av, mv = ctx.view(author), ctx.view(mate)
    seen: list[str] = []
    from brindle import visual_offers
    if visual_offers.request_intent(_prompt()) != "plan" or visual_offers._cancels(_prompt()):
        raise Failed("brindle wouldn't read the session prompt as a plan request (or reads a cancel in it)")

    # 1. the session, started as the app starts one, with the person's request
    started = a.call("POST", "/sessions", {"repo": str(a.checkout), "prompt": _prompt(), "name": "e2e baseline",
                                           "autopilot": False})
    root = (started.get("agent") or {}).get("id") or started.get("id") or (started.get("session") or {}).get("id")
    if not root:
        raise Failed(f"POST /sessions answered without a session id: {json.dumps(started)[:400]}")
    ctx.state["root"] = root

    # 2. the supervisor's plan, with its split queued behind it
    def plan_ready():
        rows = ctx.rows(author, "SELECT id, state FROM plans WHERE root_id=? ORDER BY rowid DESC", (root,))
        if not rows or rows[0]["state"] != "open":
            return None
        tasks = ctx.rows(author, "SELECT pt.worker_id, t.id, t.state FROM plan_tasks pt JOIN tasks t "
                                 "ON t.id = pt.task_id WHERE pt.plan_id=?", (rows[0]["id"],))
        return (rows[0]["id"], tasks) if len(tasks) >= len(SPLIT) else None
    plan_id, tasks = until("the supervisor to propose the plan and queue its two tasks", plan_ready, PLAN_WAIT, LOOK)
    ctx.state["plan"] = plan_id
    seen.append(f"plan {plan_id} proposed with {len(tasks)} queued tasks")
    seen.append(_runs_checkout_code(a))

    # 3. share to the org, with the teammate as a required reviewer, and ask for approval
    org = ctx.run.server.seed["org_id"]
    mate_sub = ctx.run.server.account(mate)["sub"]
    a.call("POST", f"/plans/{plan_id}/share", {"scope": {"kind": "org", "id": org},
                                                "reviewers": [{"sub": mate_sub, "required": True}]})
    doc = ctx.rows(author, "SELECT doc_id FROM plan_shares WHERE plan_id=?", (plan_id,))
    if not doc or not doc[0]["doc_id"]:
        raise Failed("sharing left no Library doc for the plan")
    doc_id = doc[0]["doc_id"]
    ctx.state["doc"] = doc_id
    plan = a.call("GET", f"/plans/{plan_id}")
    asked = a.call("POST", f"/plans/{plan_id}/versions/ask", {"rev": plan.get("rev")})
    version = asked.get("version") or 1
    seen.append(f"shared to org as doc {doc_id}; version {version} asked")

    # 4. the teammate sees the review in their Inbox and signs it off
    def review_waiting():
        return any(str(i.get("doc")) == doc_id and i.get("kind") == "review_requested" for i in mv.inbox())
    until(f"{mate}'s Inbox to show the review request", review_waiting, 180.0)
    design = m.call("GET", f"/shared-designs/{doc_id}", query={"repo": str(m.checkout)})
    m.call("POST", f"/shared-designs/{doc_id}/sign-offs", {"rev": design.get("rev"), "version": version,
                                                           "repo": str(m.checkout)})
    until(f"{mate}'s board to show the plan Approved", lambda: mv.card(doc_id).stage == "approved", 180.0)
    seen.append(f"{mate} signed off; their board: Approved")

    # 5. the author approves the version (the reader's Approve) and builds it: the queued tasks start
    # The author's daemon learns of the sign-off from the Library; until it has, its gate stays closed
    # ("Waiting on <teammate>"). Pull the review (the reader's Resend) and approve once the gate opens.
    def approve():
        a.try_call("POST", f"/plans/{plan_id}/sync", {})
        status, got = a.try_call("POST", f"/plans/{plan_id}/versions/{version}/approve", {})
        err = got.get("error") if isinstance(got, dict) else None
        if status == 409 and isinstance(err, dict) and err.get("code") == "gate_closed":
            ctx.state["gate"] = err.get("message")
            return None
        if status != 200:
            raise Failed(f"approving version {version}: HTTP {status} {json.dumps(got)[:400]}")
        return got
    approved = until("the author's daemon to see the sign-off and accept the Approve", approve, 300.0, 5.0)
    if approved.get("phase") not in ("approved", "building"):
        until("the author's approval to land", lambda: a.call("GET", f"/plans/{plan_id}").get("state") == "approved",
              180.0)
    seen.append(f"author approved version {version}")
    built = a.call("POST", f"/plans/{plan_id}/versions/{version}/build", {})
    seen.append(f"built version {version} (started: {built.get('changed')})")
    until("the author's board to show Building", lambda: av.card(doc_id).stage in ("building", "shipped"), 600.0, LOOK)
    seen.append("author's board: Building")

    # 6. the workers edit and report; the pipeline reviews and merges both
    def shipped():
        card = av.card(doc_id)
        ctx.state["author_tasks"] = [(t.get("id"), t.get("state")) for t in card.tasks]
        return card.stage == "shipped"
    until("the author's board to show Shipped (both tasks merged)", shipped, BUILD_WAIT, LOOK)
    seen.append(f"author's board: Shipped ({ctx.state['author_tasks']})")
    merged = {w["file"]: a.checkout.joinpath(w["file"]).read_text().strip() for w in SPLIT}
    wrong = {w["file"]: merged[w["file"]] for w in SPLIT if merged[w["file"]] != w["after"]}
    if wrong:
        raise Failed(f"merged but the author's checkout says {wrong}")
    seen.append("both notes say done in the author's checkout")

    # 7. the teammate's board, and the org audit log as the admin reads it
    ctx.state["mate_stage"] = mv.card(doc_id).stage
    seen.append(f"{mate}'s board: {ctx.state['mate_stage']} (expected today: approved; see uc23)")
    audit = ctx.view(ctx.person("admin")).audit()
    if audit and "error" in audit[0]:
        raise Failed(f"the admin couldn't read the org audit log: {audit[0]}")
    if not audit:
        raise Failed("the admin's org audit log is empty: it should hold at least the org's creation and invites")
    kinds = sorted({str(r.get("event") or "?") for r in audit})
    ctx.state["audit_kinds"] = kinds
    seen.append(f"admin's org audit log: {len(audit)} records ({', '.join(kinds)})")
    return "; ".join(seen)


def teammate_sees_shipped(ctx: Context) -> str:
    """Use case 23: the second person's board follows the build to Shipped. Today the
    server has no progress, so their board stays at Approved."""
    if "doc" not in ctx.state:
        raise Blocked("needs baseline-build to have run in this run")
    mate = ctx.person("edit")
    stage = ctx.view(mate).card(ctx.state["doc"]).stage
    if stage != "shipped":
        raise Gap(f"{mate}'s board shows {stage!r} while the author's shows shipped")
    return f"{mate}'s board shows shipped"


CASES = [
    Case("plus-address", "Account creation accepts a '+' address", plus_address),
    Case("side-by-side", "N brindle installations side by side share no state", side_by_side),
    Case("baseline-build", "Propose, share, sign off, build, merge: author's board to Shipped", baseline_build),
    Case("uc23-teammate-shipped", "A second person's board follows the build to Shipped", teammate_sees_shipped,
         expected_fail=True, needs=("baseline-build",)),
]


def mail_lines(mail: list[dict], people: dict) -> list[str]:
    """What the server tried to send, and the Gmail search that finds each message."""
    out = []
    names = {p["email"]: n for n, p in people.items()}
    for m in mail:
        for to in m.get("to") or []:
            when = time.strftime("%Y/%m/%d", time.localtime(m.get("at", 0)))
            state = ("sent" if m.get("sent") else
                     "not sent: BRINDLE_SMTP_PASSWORD unset" if not m.get("smtp_configured") else "send failed")
            out.append(f"to {names.get(to, '?')} <{to}>: \"{m.get('subject')}\" ({state}); confirm with Gmail "
                       f"search `to:{to} subject:\"{m.get('subject')}\" after:{when}`")
    return out
