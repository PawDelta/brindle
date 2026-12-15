"""The use cases. Each is a function of the open run that returns what it observed,
raises Failed (with what it saw instead), or Blocked (with what it needs).

A case marked ``expected_fail`` checks behaviour the plan-ownership feature
adds: today it must fail with ``Gap`` (that gap and nothing else), and the
report says ``FAIL (expected today)``. When the feature lands it passes, and
the report shows ``PASS (remove the expected-fail mark)`` until the mark goes.
"""

from __future__ import annotations

import json
import pathlib
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote

from common import Blocked, Failed, pause, until
from driver import View, _approved
from harness import Run, recipients

PLAN_WAIT = 15 * 60.0        # the supervisor writing the plan and queuing its split
BUILD_WAIT = 45 * 60.0       # real workers editing, the pipeline reviewing and merging both
LOOK = 10.0                  # seconds between looks during long waits

PLAN_TITLE = "E2E: mark both notes done"
SPLIT = [
    {"id": "w1", "title": "Mark note one done", "file": "notes/one.txt", "before": "one: todo", "after": "one: done"},
    {"id": "w2", "title": "Mark note two done", "file": "notes/two.txt", "before": "two: todo", "after": "two: done"},
]


class AppInboxBehind(Exception):
    """The server's Inbox feed holds what a step expects, the app's Inbox doesn't show it."""


CHEAP = "cheap"              # daemon routes and the Library only: no agent CLI runs
WORKERS = "workers"          # starts real supervisors and workers (Claude), minutes and tokens


@dataclass
class Step:
    """One thing a case does or checks; ``text`` is what ``run.py --list`` shows."""
    text: str
    do: Callable[["Context"], str | None]


@dataclass
class Case:
    id: str
    title: str
    run: Callable[["Context"], str] | None = None
    expected_fail: bool = False
    needs: tuple[str, ...] = ()        # the case ids whose state this one reads
    steps: list[Step] = field(default_factory=list)
    cost: str = CHEAP

    def execute(self, ctx: "Context") -> str:
        """The case's own function, or its steps in order (each one's observation, joined). Whatever a
        step changed outside its own plan (a checkout moved aside, a daemon stopped, a membership
        deactivated, a fault armed on the wire) it registers an undo for, and every undo runs once
        the case ends, passed or not, so one failed case never breaks the ones after it; among them,
        closing every session the case started (``Context.begin``)."""
        ctx.begin()
        try:
            got = self.run(ctx) if self.run is not None else self._steps(ctx)
        except (Failed, Blocked) as e:
            left = ctx.unwind()
            if left:
                raise type(e)(f"{e}; and putting back what it changed failed: {'; '.join(left)}") from e
            raise
        except BaseException:
            ctx.unwind()
            raise
        left = ctx.unwind()
        if left:
            raise Failed(f"every step passed, but putting back what the case changed failed: {'; '.join(left)}")
        return got

    def _steps(self, ctx: "Context") -> str:
        seen = []
        for n, step in enumerate(self.steps, 1):
            try:
                got = step.do(ctx)
            except Failed as e:
                raise type(e)(f"step {n} ({step.text}): {e}") from e
            except Blocked as e:
                raise Blocked(f"step {n} ({step.text}): {e}") from e
            if got:
                seen.append(got)
        if ctx.state.get("behind"):
            raise Failed("every other step passed, but " + "; ".join(ctx.state["behind"])
                         + f" (steps: {'; '.join(seen)})")
        return "; ".join(seen)

    def lines(self) -> list[str]:
        if self.run is not None:
            return [line.strip() for line in (self.run.__doc__ or "").strip().splitlines() if line.strip()]
        return [step.text for step in self.steps]


class Context:
    """The open run plus what earlier cases left for later ones."""

    def __init__(self, run: Run) -> None:
        self.run = run
        self.state: dict = {}            # baseline_doc, set by baseline-build, outlives every case
        self.undos: list[tuple[str, Callable[[], None]]] = []

    def begin(self) -> None:
        """A stepped case starts with no plan of its own; mail and audit are counted from here."""
        for k in ("doc", "plan", "version", "root", "behind", "losers", "winner", "loser", "branches", "unpushed",
                  "done", "rev_before", "answers"):
            self.state.pop(k, None)
        self.count_from_here()
        self.undos = []
        # Undos run last first: the case's sessions are closed, then main is put back under them.
        mains = self.run.repo.mains([inst.checkout for inst in self.run.installs.values()])
        self.undo("put main back in origin and every checkout", lambda: self.run.repo.put_back(mains))
        before = {name: self._sessions(name) for name in self.run.installs}
        self.undo("close the sessions the case started", lambda: self._close_sessions_since(before))

    def count_from_here(self) -> None:
        """Mail and audit records from now on are the case's: the time, and what the run's Mailpit holds now."""
        self.state["t0"] = time.time()
        if self.run.mailpit is not None:
            self.state["mail_before"] = {m.get("ID") for m in self.run.mailpit.messages()}

    def _sessions(self, name: str) -> set[str]:
        """The ids of one installation's open sessions (supervisors not closed), from its database."""
        try:
            return {r["id"] for r in self.rows(name, "SELECT id FROM agents WHERE parent_id IS NULL"
                                                     " AND dismissed_at IS NULL")}
        except sqlite3.Error:             # no database yet: no session
            return set()

    def _close_sessions_since(self, before: dict[str, set[str]]) -> None:
        """Close every session an installation opened since ``before`` (its supervisor and every
        agent under it, as the app's Close does), so a case never leaves one running for the next:
        a session running in a checkout makes the next one started there ask where to run
        (409 ``running``). Registered at the case's start, this undo runs last, after any that
        starts a stopped installation again; one still stopped is skipped."""
        failed = []
        for name, inst in self.run.installs.items():
            if not inst.running:
                continue
            for root in sorted(self._sessions(name) - before.get(name, set())):
                try:
                    inst.call("POST", f"/sessions/{quote(root, safe='')}/close", {})
                except Exception as e:  # noqa: BLE001 - close the rest; report each that stayed open
                    failed.append(f"{name}'s session {root}: {e}")
        if failed:
            raise Failed("sessions left open: " + "; ".join(failed))

    def undo(self, label: str, fn: Callable[[], None]) -> None:
        """Run ``fn`` when the case ends, however it ends (it must do nothing when already undone)."""
        self.undos.append((label, fn))

    def unwind(self) -> list[str]:
        """Every registered undo, last first; what failed."""
        failed = []
        while self.undos:
            label, fn = self.undos.pop()
            try:
                fn()
            except Exception as e:  # noqa: BLE001 - every undo runs; each failure is reported
                failed.append(f"{label}: {e}")
        return failed

    def view(self, name: str) -> View:
        return View(self.run.installs[name], self.run.server)

    def person(self, access: str) -> str:
        return next(p.name for p in self.run.people if p.access == access)

    def inst(self, name: str):
        return self.run.installs[name]

    def sub(self, name: str) -> str:
        return self.run.server.account(name)["sub"]

    def name_of(self, sub: str | None) -> str | None:
        if sub is None:
            return None
        return next((n for n, a in self.run.server.seed["accounts"].items() if a["sub"] == sub), sub)

    @property
    def doc(self) -> str:
        if "doc" not in self.state:
            raise Blocked("no plan seeded in this case")
        return self.state["doc"]

    def copy(self, name: str) -> dict | None:
        """``name``'s local copy of this case's plan: the author's own plan, anyone else's import."""
        if name == "author" and self.state.get("plan"):
            rows = self.rows(name, "SELECT id, state, root_id FROM plans WHERE id=?", (self.state["plan"],))
        else:
            rows = self.rows(name, "SELECT id, state, root_id FROM plans WHERE json_extract(origin, '$.doc_id')=? "
                                   "ORDER BY rowid DESC", (self.doc,))
        return rows[0] if rows else None

    def py(self, name, code: str, payload: dict) -> dict:
        """Run ``code`` with an installation's brindle and home (``name``, or the installation itself),
        for what no daemon route does (a supervisor's own call, say); it reads JSON on stdin and prints
        one JSON line."""
        import subprocess

        inst = self.inst(name) if isinstance(name, str) else name
        got = subprocess.run([inst.python, "-c", code], input=json.dumps(payload), env=inst.env(),
                             cwd=str(inst.home), capture_output=True, text=True)
        if got.returncode != 0:
            raise Failed(f"{inst.person.name}'s brindle: {got.stderr.strip()[-800:]}")
        return json.loads(got.stdout.strip().splitlines()[-1])

    def rows(self, name, sql: str, args: tuple = ()) -> list[dict]:
        """Read-only look at one test installation's database (``name``, or the installation itself),
        for ids no route lists."""
        path = (self.run.installs[name] if isinstance(name, str) else name).home / "brindle.db"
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
    seen = (f"{len(plus)} plus-addresses accepted by own_sign_in.clean_email; "
            f"{len(joined)} invited by plus-address and joined the team org with the address unchanged")
    pit = ctx.run.mailpit
    if pit is None:
        return seen
    # The invite email, delivered: exactly one per invitee, at their plus-address as given (the seed sent
    # them before any case ran, and plus-address runs before any case that starts another Library).
    got = pit.messages()
    counts = {n: sum(1 for m in got if plus[n]["email"].lower() in recipients(m) and m.get("Subject") == INVITE_MAIL)
              for n in joined}
    wrong = {n: c for n, c in counts.items() if c != 1}
    if wrong:
        raise Failed(f"the run's Mailpit received these counts of \"{INVITE_MAIL}\" (not one each): {wrong}")
    return seen + f"; the run's Mailpit received one invite email \"{INVITE_MAIL}\" at each of the {len(counts)} plus-addresses"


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


def _prompt(chain: bool = False, tag: str = "") -> str:
    """The real supervisor's instructions. ``chain``: each worker after the first waits for the one
    before it to merge (``after`` in the split, ``depends_on`` in its assign), so it starts only once
    that one has merged and is still at work for minutes after. ``tag``: a prefix for the workers'
    branch names (``e2e/<tag><worker>``), one of each plan's own: a branch an earlier case left (kept
    by a release, with its commits) is never one a later case's worker starts on."""
    sections = [
        {"id": "context", "title": "Context", "markdown": "Two notes in this test repo still say todo."},
        {"id": "goals", "title": "Goals", "markdown": "Both notes say done."},
        {"id": "proposed-design", "title": "Proposed design",
         "markdown": "Edit each note in its own task: notes/one.txt and notes/two.txt."},
        {"id": "risks", "title": "Risks", "markdown": "None: two one-line text edits."},
        {"id": "rollout", "title": "Rollout", "markdown": "Merge both tasks."},
        {"id": "open-questions", "title": "Open questions", "markdown": "None."},
    ]
    prev = {w["id"]: SPLIT[i - 1]["id"] for i, w in enumerate(SPLIT) if chain and i}
    split = [{"id": w["id"], "title": w["title"], "files": [w["file"]],
              "test": f"grep -qx '{w['after']}' {w['file']}",
              **({"after": [prev[w["id"]]]} if w["id"] in prev else {})} for w in SPLIT]
    assigns = "\n".join(
        f"   - plan_worker \"<plan id>:{w['id']}\", agent_profile \"dev.claude-haiku\", weight \"light\", "
        f"files [\"{w['file']}\"], branch \"e2e/{tag}{w['id']}\", "
        + (f"depends_on [\"e2e/{tag}{prev[w['id']]}\"], " if w["id"] in prev else "")
        + f"done_when \"grep -qx '{w['after']}' {w['file']} "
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
    then Shipped. What the teammate's board shows once it shipped is recorded
    here and judged by uc23, which reads the document from ``baseline_doc``."""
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
    ctx.state["doc"] = ctx.state["baseline_doc"] = doc_id     # baseline_doc outlives later cases (uc23)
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
    seen.append(f"{mate}'s board: {ctx.state['mate_stage']} (uc23 checks it shows Shipped)")
    audit = ctx.view(ctx.person("admin")).audit()
    if audit and "error" in audit[0]:
        raise Failed(f"the admin couldn't read the org audit log: {audit[0]}")
    if not audit:
        raise Failed("the admin's org audit log is empty: it should hold at least the org's creation and invites")
    kinds = sorted({str(r.get("event") or "?") for r in audit})
    ctx.state["audit_kinds"] = kinds
    seen.append(f"admin's org audit log: {len(audit)} records ({', '.join(kinds)})")
    return "; ".join(seen)


# -- the plan-ownership use cases (docs/design/plan-ownership/spec.md section 6) -------------------
#
# Each is a list of steps. A step either acts, through the daemon route the app calls (or, where the
# person's own app has no route for it, the call the person's brindle makes), or checks what one or more
# people see: their board's column for the plan, its owner and builder and the actions their card offers
# (the design detail through their own daemon), their Inbox (the server's feed and the app's Inbox, from
# their daemon), the email the server recorded, the org audit log (as the admin reads it) and their
# machine's local copy of the plan.

EVERYONE = ("author", "mate1", "mate2", "commenter", "admin")
EDITORS = ("mate1", "mate2")
OK = "ok"
REFUSED = "refused"              # local(..., REFUSED): a 4xx refusal whatever its code, the taken copy left unchanged
NONE = "none"                    # local=NONE: no local copy of the plan at all
CARD = "card"                    # rev=CARD: the revision on the presser's own card
WINNER, LOSER = "winner", "loser"   # the two sides of the last race
ASSIGNED_MAIL = "A plan was assigned to you on brindle"
INVITE_MAIL = "You're invited to join Plan ownership e2e team on brindle"   # web_server.py names the team org
OWNERSHIP_KINDS = ("plan_taken", "plan_released", "plan_assigned", "plan_moved", "plan_admin_released")
ANY = object()
QUICK = 90.0                     # seconds a notice, a sync or a card has to show what a step expects

SEED_SECTIONS = [
    {"id": "context", "title": "Context", "markdown": "Two notes in this test repo still say todo."},
    {"id": "goals", "title": "Goals", "markdown": "Both notes say done."},
    {"id": "proposed-design", "title": "Proposed design",
     "markdown": "Edit each note in its own task: notes/one.txt and notes/two.txt."},
    {"id": "risks", "title": "Risks", "markdown": "None: two one-line text edits."},
    {"id": "rollout", "title": "Rollout", "markdown": "Merge both tasks."},
    {"id": "open-questions", "title": "Open questions", "markdown": "None."},
]
SEED_SPLIT = [{"id": w["id"], "title": w["title"], "files": [w["file"]],
               "test": f"grep -qx '{w['after']}' {w['file']}"} for w in SPLIT]
SEED_DECISIONS = [{"id": "order", "title": "Which note is edited first", "mine": "one", "options": [
    {"id": "one", "label": "Note one first"}, {"id": "two", "label": "Note two first"}]}]

# A supervisor's plan without an agent CLI: a session whose supervisor runs no process (the subagent
# provider), the person's ask for a planning doc, and its proposal, as the supervisor's propose_plan makes it.
SEED = (
    "import json, secrets, sys, time\n"
    "from brindle import plans, visual_offers, workspaces\n"
    "from brindle.db import DB, Agent\n"
    "a = json.loads(sys.stdin.read())\n"
    "db = DB()\n"
    "ws = workspaces.adopt_root(db, a['repo'])\n"
    "root = Agent('e2e-' + secrets.token_hex(4), ws.id, 'supervisor', 'subagent', None, 'interactive', 'idle',"
    " '', None, time.time())\n"
    "db.add_agent(root)\n"
    "visual_offers.person_spoke(db, root, 'Make me a planning doc.')\n"
    "p = plans.propose(db, root, a['markdown'], sections=a['sections'], split=a['split'], title=a['title'],"
    " decisions=a['decisions'])\n"
    "print(json.dumps({'plan': p['id'], 'root': root.id}))\n")

# The supervisor's own calls a case makes on a plan it holds (no daemon route makes them).
REVISE = (
    "import json, sys\n"
    "from brindle import plans\n"
    "from brindle.db import DB\n"
    "a = json.loads(sys.stdin.read())\n"
    "db = DB()\n"
    "p = plans.get(db, a['plan'])\n"
    "try:\n"
    "    plans.propose(db, db.get_agent(p['root_id']), a['markdown'], sections=a['sections'], split=a['split'],"
    " plan_id=a['plan'])\n"
    "    print(json.dumps({'ok': True}))\n"
    "except Exception as e:\n"
    "    print(json.dumps({'ok': False, 'code': getattr(e, 'code', type(e).__name__), 'message': str(e)}))\n")
PROGRESS = (
    "import json, sys\n"
    "from brindle import plan_ownership\n"
    "from brindle.db import DB\n"
    "a = json.loads(sys.stdin.read())\n"
    "try:\n"
    "    print(json.dumps({'ok': bool(plan_ownership.publish_progress(DB(), a['plan']))}))\n"
    "except Exception as e:\n"
    "    print(json.dumps({'ok': False, 'code': getattr(e, 'code', type(e).__name__), 'message': str(e)}))\n")
HANDOVER = (
    "import json, sys\n"
    "from brindle import plans, sessions, workspaces\n"
    "from brindle.db import DB\n"
    "a = json.loads(sys.stdin.read())\n"
    "db = DB()\n"
    "dest = db.get_workspace(a['dest']) if a.get('dest') else workspaces.create(db, a['repo'], a['branch']).workspace\n"
    # A handover that starts a supervisor launches it (agents.spawn refuses one on the subagent provider, which
    # starts nothing): the shell provider launches a plain shell in this installation's own tmux server, no Claude.
    "new = sessions.handover_to(db, a['root'], dest, 'e2e handover', provider='shell').agent\n"
    "held = [r[0] for r in db.conn.execute('SELECT id FROM plans WHERE root_id=?', (new.id,))]\n"
    "print(json.dumps({'root': new.id, 'workspace': dest.id, 'plans': held}))\n")


def _who(ctx: Context, name: str) -> str:
    """A person's name, the race's winner or loser resolved."""
    if name in (WINNER, LOSER):
        if name not in ctx.state:
            raise Blocked(f"no race has run in this case to name its {name}")
        return ctx.state[name]
    return name


def _people(ctx: Context, who) -> list[str]:
    return [_who(ctx, n) for n in ((who,) if isinstance(who, str) else who)]


def _short(got) -> str:
    return json.dumps(got)[:500]


def _error(got) -> dict:
    err = got.get("error") if isinstance(got, dict) else None
    return err if isinstance(err, dict) else {}


def _code(got) -> str | None:
    """An answer's error code: brindle's ``{"error": {"code"}}`` or the server's ``{"error": "<code>"}``."""
    err = got.get("error") if isinstance(got, dict) else None
    return err.get("code") if isinstance(err, dict) else err if isinstance(err, str) else None


def _judge(ctx: Context, who: str, what: str, status: int, got, expect: str, holder: str | None = None) -> str:
    """The answer to ``who``'s ``what``: 200, or refused with code ``expect`` (naming ``holder``)."""
    if expect == OK:
        if status != 200:
            raise Failed(f"{who} {what}: HTTP {status} {_short(got)}")
        return f"{who} {what}: ok"
    err = _error(got)
    if status == 200 or err.get("code") != expect:
        raise Failed(f"{who} {what}: expected a refusal {expect!r}, got HTTP {status} {_short(got)}")
    if holder is not None:
        named = (err.get("holder") or {}).get("id")
        if named != ctx.sub(_who(ctx, holder)):
            raise Failed(f"{who} {what}: refused {expect} naming {ctx.name_of(named)}, not {_who(ctx, holder)}")
    return f"{who} {what}: refused {expect}" + (f" naming {_who(ctx, holder)}" if holder else "")


def _body(ctx: Context, who: str, body: dict) -> dict:
    out = dict(body)
    for k in ("to", "expected_owner"):
        if isinstance(out.get(k), str):
            out[k] = ctx.sub(_who(ctx, out[k]))
    if out.get("rev") == CARD:
        out["rev"] = (ctx.view(who).record(ctx.doc).get("design") or {}).get("rev")
    return out


def _press(ctx: Context, who: str, action: str, body: dict):
    path = f"/library/designs/{quote(ctx.doc, safe='')}/ownership/{action}"
    return ctx.inst(who).try_call("POST", path, _body(ctx, who, body))


def _describe(body: dict) -> str:
    bits = [f"{k} {v}" for k, v in body.items() if k not in ("note", "reason")]
    return f" ({', '.join(bits)})" if bits else ""


def act(who: str, action: str, expect: str = OK, *, holder: str | None = None, **body) -> Step:
    """``who`` presses ``action`` (take, assign, release, admin-release, build) on their board."""
    then = "" if expect == OK else f": refused {expect}" + (f" naming {holder}" if holder else "")
    label = "Build" if action == "build" else action

    def do(ctx: Context) -> str:
        who_ = _who(ctx, who)
        status, got = _press(ctx, who_, action, body)
        ctx.state.setdefault("answers", {})[(who_, action)] = got
        return _judge(ctx, who_, label, status, got, expect, holder)
    return Step(f"{who} presses {label}{_describe(body)} on the board{then}", do)


# The sign-in refusals brindle gives for the Library: the Library refused the sign-in (signed_out), or
# brindle holds none to send (not_entitled, as GET /analysis-docs answers then).
SIGN_IN_REFUSALS = ("signed_out", "not_entitled")


def signed_out_presses(who: str, action: str) -> Step:
    """``who``, whose sign-ins an admin's deactivation ended, presses ``action``; then reopens brindle (a
    restart refreshes the sign-in, which the Library refuses, so brindle holds none) and presses it again.
    Both presses are refused with the sign-in refusal the other Library actions give, never a 500."""
    def do(ctx: Context) -> str:
        name = _who(ctx, who)
        inst = ctx.inst(name)
        seen = []
        for n in (1, 2):
            if n == 2:
                _stopped(ctx, inst)
                inst.start()
            status, got = _press(ctx, name, action, {})
            code = _code(got)
            if not (400 <= status < 500 and code in SIGN_IN_REFUSALS):
                raise Failed(f"{name}'s {action} while signed out{' after reopening brindle' if n == 2 else ''}: "
                             f"HTTP {status} {_short(got)} (expected a sign-in refusal, "
                             f"{' or '.join(SIGN_IN_REFUSALS)})")
            seen.append(f"{status} {code}")
        return f"{name} {action} while signed out: {seen[0]}; after reopening brindle: {seen[1]}"
    return Step(f"{who}, signed out by the deactivation, presses {action}, reopens brindle and presses it again: "
                "each is refused with the sign-in refusal the other Library actions give (never a 500)", do)


def race(first: tuple, second: tuple, loser: str) -> Step:
    """Two presses at once, each ``(who, action, body)``: exactly one goes through, the other is
    refused ``loser`` naming the winner. Later steps name them WINNER and LOSER."""
    def do(ctx: Context) -> str:
        sides = {first[0]: first, second[0]: second}
        bodies = {who: _body(ctx, who, body) for who, _, body in sides.values()}   # cards read before the start
        start, out = threading.Barrier(2), {}

        def go(who: str, action: str) -> None:
            path = f"/library/designs/{quote(ctx.doc, safe='')}/ownership/{action}"
            start.wait()
            out[who] = ctx.inst(who).try_call("POST", path, bodies[who])
        threads = [threading.Thread(target=go, args=(who, action)) for who, action, _ in sides.values()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        won = [who for who, (status, _) in out.items() if status == 200]
        if len(won) != 1:
            raise Failed(f"expected exactly one to go through: {({w: (s, _short(g)) for w, (s, g) in out.items()})}")
        winner = won[0]
        other = next(who for who in out if who != winner)
        ctx.state.update(winner=winner, loser=other)
        ctx.state.setdefault("losers", []).append((other, loser))
        _judge(ctx, other, sides[other][1], *out[other], loser, holder=winner)
        return f"{winner} won the race; {other} was refused {loser} naming {winner}"
    a, b = first, second
    return Step(f"{a[0]} presses {a[1]} and {b[0]} presses {b[1]} at the same moment: one goes through, the other "
                f"is refused {loser} naming who won", do)


def _feed(ctx: Context, name: str) -> list[dict]:
    """``name``'s Inbox items about ownership of this case's plan, as the server's feed holds them."""
    status, got = ctx.run.server.api("GET", "/me/inbox", name)
    if status != 200:
        raise Failed(f"{name}'s Inbox feed on the server: HTTP {status} {_short(got)}")
    items = got.get("items", []) if isinstance(got, dict) else got
    return [i for i in items if i.get("doc_id") == ctx.doc and i.get("kind") in OWNERSHIP_KINDS]


def _look(ctx: Context, name: str, want: dict) -> bool:
    """True when ``name`` sees everything ``want`` names; Failed with what they see instead."""
    from driver import doc_queue, stage_of

    view = ctx.view(name)
    record = view.record(ctx.doc)
    ownership = (record.get("design") or {}).get("ownership") or {}
    inbox = view.inbox()
    seen, wrong, app_wrong = {}, [], None

    def person(block) -> str | None:
        return ctx.name_of((block or {}).get("id")) if block else None
    if want["column"] is not ANY:
        seen["column"] = stage_of(ctx.doc, doc_queue(inbox), record)
    if want["owner"] is not ANY:
        seen["owner"] = person(ownership.get("owner"))
    if want["builder"] is not ANY:
        seen["builder"] = person((ownership.get("build") or {}).get("by"))
    if want["assigned_by"] is not ANY:
        seen["assigned_by"] = person((ownership.get("assigned") or {}).get("by"))
    if want["can"] is not ANY:
        seen["can"] = tuple(sorted(k for k, v in (ownership.get("can") or {}).items() if v))
    if want["local"] is not ANY:
        copy = ctx.copy(name)
        seen["local"] = NONE if copy is None else copy["state"]
    for k, v in seen.items():
        expected = want[k]
        if k in ("owner", "builder", "assigned_by") and expected is not None:
            expected = _who(ctx, expected)
        if k == "can":
            expected = tuple(sorted(expected))
        if v != expected:
            wrong.append(f"{k} {v!r}, not {expected!r}")
    if want["inbox"] is not ANY:
        feed = _feed(ctx, name)
        app = [i for i in inbox if str(i.get("doc")) == ctx.doc and i.get("kind") in OWNERSHIP_KINDS]
        on_server = sorted({i["kind"] for i in feed})
        in_app = sorted({i["kind"] for i in app})
        expected = [] if want["inbox"] is None else [want["inbox"]]
        if on_server != expected:
            wrong.append(f"the server's Inbox feed holds {on_server or 'nothing'}, not {expected or 'nothing'}")
        elif in_app != expected:
            # Kept apart: the case goes on, so its other checks still run, and fails at its end with this.
            app_wrong = (f"{name}'s app Inbox (GET /v1/inbox) shows {in_app or 'nothing'} while the server's "
                         f"feed holds {on_server or 'nothing'}")
    if wrong:
        raise Failed(f"{name} sees " + "; ".join(wrong))
    if want["inbox"] is not ANY and app_wrong:
        raise AppInboxBehind(app_wrong)
    return True


def sees(who, *, column=ANY, owner=ANY, builder=ANY, assigned_by=ANY, can=ANY, inbox=ANY, local=ANY,
         within: float = QUICK) -> Step:
    """What ``who`` (a name, several, or EVERYONE) sees once it settles: their board's ``column``, the
    card's ``owner``, ``builder`` and ``assigned_by`` (None: nobody), the actions it offers (``can``), the one
    ownership notice in their Inbox (None: none), and their machine's copy's state (NONE: no copy)."""
    want = dict(column=column, owner=owner, builder=builder, assigned_by=assigned_by, can=can, inbox=inbox,
                local=local)
    parts = []
    names = {"column": "column {}", "owner": "owner {}", "builder": "builder {}", "assigned_by": "assigned by {}",
             "can": "card offers {}", "inbox": "Inbox {}", "local": "local copy {}"}
    for k, fmt in names.items():
        v = want[k]
        if v is ANY:
            continue
        if k == "can":
            v = ", ".join(v) if v else "no action"
        elif k == "inbox":
            v = "no ownership notice" if v is None else f"'{v}' (server feed and app)"
        elif k == "local":
            v = "none" if v == NONE else f"'{v}'"
        elif v is None:
            v = "nobody"
        parts.append(fmt.format(v))
    label = "everyone" if who == EVERYONE else who if isinstance(who, str) else ", ".join(who)

    def do(ctx: Context) -> str:
        noted = len(ctx.state.get("behind", []))
        for name in _people(ctx, who):
            end, last, behind = time.monotonic() + within, None, False
            while True:
                try:
                    _look(ctx, name, want)
                    break
                except AppInboxBehind as e:
                    last, behind = e, True
                except (Failed, OSError, ValueError, KeyError, sqlite3.OperationalError) as e:
                    last, behind = e, False
                if time.monotonic() > end:
                    if behind:      # everything else settled: note it, and let the case's other steps run
                        ctx.state.setdefault("behind", []).append(str(last))
                        break
                    raise Failed(f"{name}'s view to settle: not within {within:.0f}s: {last}")
                pause(2.0)
        lag = " (the server's feed only: the app's Inbox doesn't show it)" if len(
            ctx.state.get("behind", [])) > noted else ""
        return f"{label}: {', '.join(parts)}{lag}"
    return Step(f"{label} sees: {', '.join(parts)}", do)


def _mail_since(ctx: Context) -> list[dict]:
    """The email that went out since the case began, each as {"to": [addresses], "subject"}: what the run's
    Mailpit received (read from its API), or, with run.py --real-smtp (no Mailpit), what the server's mail
    log says it sent through Workspace SMTP."""
    pit = ctx.run.mailpit
    if pit is not None:
        before = ctx.state.get("mail_before", set())
        return [{"to": recipients(m), "subject": m.get("Subject") or ""} for m in pit.messages()
                if m.get("ID") not in before]
    return [{"to": [a.lower() for a in m.get("to") or []], "subject": m.get("subject") or ""}
            for m in ctx.run.server.mail() if m.get("at", 0) >= ctx.state["t0"] and m.get("sent")]


def _mail_to(ctx: Context, name: str, subject: str) -> list[dict]:
    email = next(p.email for p in ctx.run.people if p.name == name).lower()
    return [m for m in _mail_since(ctx) if email in m["to"] and m["subject"] == subject]


def _mail_where(ctx: Context) -> str:
    return "the run's Mailpit received" if ctx.run.mailpit is not None else "Workspace SMTP sent"


def mailed(to: str, subject: str = ASSIGNED_MAIL, count: int = 1) -> Step:
    """``count`` email(s) to ``to``'s address with exactly ``subject`` went out since the case began: received
    by the run's Mailpit (or, with --real-smtp, sent through Workspace SMTP by the server's own account)."""
    def do(ctx: Context) -> str:
        name = _who(ctx, to)
        if count:
            until(f"the email to {name}", lambda: len(_mail_to(ctx, name, subject)) >= count, QUICK, 2.0)
        got = len(_mail_to(ctx, name, subject))
        if got != count:
            raise Failed(f"{_mail_where(ctx)} {got} emails \"{subject}\" to {name}, not {count}")
        return f"{_mail_where(ctx)} {count} email(s) \"{subject}\" to {name}'s address"
    return Step(f"the run's mail server received {count} email \"{subject}\" to {to}", do)


def no_mail() -> Step:
    def do(ctx: Context) -> str:
        sent = [m for m in _mail_since(ctx) if "plan" in m["subject"].lower()]
        if sent:
            raise Failed(f"{_mail_where(ctx)} {[(m['to'], m['subject']) for m in sent]}")
        return f"{_mail_where(ctx)} no email about the plan"
    return Step("the run's mail server received no email about the plan", do)


def _when(ts) -> float:
    if isinstance(ts, (int, float)):
        return float(ts) / (1000 if ts > 1e12 else 1)
    from datetime import datetime

    try:
        return datetime.fromisoformat(str(ts).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def audited(event: str, count: int = 1, detail: dict | None = None) -> Step:
    """The org audit log, as the admin reads it, holds ``count`` ``analysis_docs.design_<event>`` entries
    for this plan since it was seeded, each with ``detail`` (people by name)."""
    full = "analysis_docs.design_" + event
    shown = "".join(f", {k} {v}" for k, v in (detail or {}).items())

    def do(ctx: Context) -> str:
        want = {k: ctx.sub(_who(ctx, v)) if v in EVERYONE + (WINNER, LOSER) else v for k, v in (detail or {}).items()}

        def entries() -> list[dict]:
            got = ctx.view("admin").audit(full, since=ctx.state["t0"] - 2)
            if got and "error" in got[0]:
                raise Failed(f"the admin couldn't read the audit log: {got[0]}")
            return [r for r in got if r.get("event") == full and (r.get("detail") or {}).get("doc_id") == ctx.doc
                    and _when(r.get("ts")) >= ctx.state["t0"] - 2
                    and all((r.get("actor") if k == "actor" else (r.get("detail") or {}).get(k)) == v
                            for k, v in want.items())]
        def near() -> str:
            every = [r for r in ctx.view("admin").audit() if (r.get("detail") or {}).get("doc_id") == ctx.doc]
            return json.dumps([{k: r.get(k) for k in ("ts", "event", "actor", "detail")} for r in every
                               if not str(r.get("event", "")).endswith("read")])[:3000]
        try:
            if count:
                until(f"{count} audit entries {full}", lambda: len(entries()) >= count, QUICK, 2.0)
        except Failed as e:
            raise Failed(f"{e}; the plan's entries (reads left out), from t0 {ctx.state['t0']:.0f}: {near()}") from e
        got = entries()
        if len(got) != count:
            raise Failed(f"{len(got)} audit entries {full}{shown}, not {count}: {_short(got)}; the plan's entries: "
                         f"{near()}")
        return f"{count} x {event} audited"
    return Step(f"the admin's audit log holds {count} '{event}' entr{'y' if count == 1 else 'ies'} for the plan"
                f"{shown}", do)


def refusals_audited(code: str) -> Step:
    """One refusal entry per person the races refused ``code`` (the server audits each caller, plan and
    code once)."""
    def do(ctx: Context) -> str:
        losers = sorted({who for who, c in ctx.state.get("losers", []) if c == code})
        for who in losers:
            audited("ownership_refused", 1, {"code": code, "actor": who}).do(ctx)
        return f"one '{code}' refusal audited for each of {losers}"
    return Step(f"the admin's audit log holds one '{code}' refusal for each person the races refused it", do)


def local(who: str, verb: str, expect: str = OK) -> Step:
    """``who``'s own app on their copy of the plan: read, sync (the reader's Resend), approve, build."""
    def do(ctx: Context) -> str:
        name = _who(ctx, who)
        copy = ctx.copy(name)
        if copy is None:
            raise Failed(f"{name} has no copy of the plan")
        version = ctx.state.get("version") if name == "author" else 1
        method, path, body = {
            "read": ("GET", f"/plans/{copy['id']}", None),
            "sync": ("POST", f"/plans/{copy['id']}/sync", {}),
            "approve": ("POST", f"/plans/{copy['id']}/versions/{version}/approve", {}),
            "build": ("POST", f"/plans/{copy['id']}/versions/{version}/build", {}),
            "draft": ("POST", f"/plans/{copy['id']}/draft", {}),          # the reader's Revise: a new draft
            "ask": ("POST", f"/plans/{copy['id']}/versions/ask", None),   # ask for approval of the draft
        }[verb]
        if verb == "ask":
            body = {"rev": ctx.inst(name).call("GET", f"/plans/{copy['id']}")["rev"]}
        versions = "SELECT version, state, approved_at, built_at FROM plan_versions WHERE plan_id=? ORDER BY version"
        before = ctx.rows(name, versions, (copy["id"],))
        status, got = ctx.inst(name).try_call(method, path, body)
        if expect != REFUSED:
            return _judge(ctx, name, f"{verb}s their copy", status, got, expect)
        # The spec (plan state `taken`, section 2) says a taken copy refuses Approve and Build; it names no code.
        after, now = ctx.copy(name) or {}, ctx.rows(name, versions, (copy["id"],))
        if not 400 <= status < 500 or after.get("state") != "taken" or now != before:
            raise Failed(f"{name} {verb}s their taken copy: HTTP {status} {_short(got)}; the copy is now "
                         f"{after.get('state')!r}; its versions {before} -> {now}")
        return f"{name} {verb}s their copy: refused (HTTP {status} {_code(got)}); the copy stays taken, unchanged"
    then = "" if expect == OK else f": refused {expect}"
    return Step(f"{who} {verb}s their own copy of the plan in their app{then}", do)


def _stopped(ctx: Context, inst) -> None:
    """Stop ``inst``'s daemon, and have it started again when the case ends if nothing has by then."""
    inst.stop()
    ctx.undo(f"start {inst.person.name}'s brindle again", lambda: None if inst.running else inst.start())


def stop(who: str) -> Step:
    def do(ctx: Context) -> str:
        _stopped(ctx, ctx.inst(who))
        return f"{who}'s brindle stopped"
    return Step(f"{who}'s brindle is stopped (their app goes offline)", do)


def start(who: str) -> Step:
    def do(ctx: Context) -> str:
        ctx.inst(who).start()
        return f"{who}'s brindle started again"
    return Step(f"{who}'s brindle starts again", do)


def checkout_away(who: str, away: bool = True) -> Step:
    """Move ``who``'s checkout of the test repo aside (or back): their machine has no copy of it."""
    def do(ctx: Context) -> str:
        inst = ctx.inst(who)
        aside = inst.checkout.with_name(inst.checkout.name + ".away")

        def back() -> None:
            if aside.exists() and not inst.checkout.exists():
                aside.rename(inst.checkout)
        if away:
            inst.checkout.rename(aside)
            ctx.undo(f"put {who}'s checkout back", back)
        else:
            back()
        return f"{who}'s checkout {'moved aside' if away else 'back'}"
    return Step(f"{who}'s checkout of the repository is {'moved aside' if away else 'put back'}", do)


def check(text: str, fn: Callable[[Context], str]) -> Step:
    return Step(text, fn)


# -- seeding a plan ---------------------------------------------------------------------------------


def _share(ctx: Context, plan_id: str) -> None:
    """To the org with comment access, and edit for the two teammates (the admin and the commenter
    can comment)."""
    a = ctx.inst("author")
    grants = {ctx.sub(n): {"can_edit": True, "can_suggest": True, "can_comment": True} for n in EDITORS}
    a.call("POST", f"/plans/{plan_id}/share", {"scope": {"kind": "org", "id": ctx.run.server.seed["org_id"]},
                                                "access": "comment", "permissions": grants})
    doc = ctx.rows("author", "SELECT doc_id FROM plan_shares WHERE plan_id=?", (plan_id,))
    if not doc or not doc[0]["doc_id"]:
        raise Failed("sharing left no Library doc for the plan")
    ctx.state["doc"] = doc[0]["doc_id"]


def _real_plan(ctx: Context, chain: bool = False) -> str:
    """The author's real supervisor proposes the two-task plan and queues its split (baseline-build's steps 1-2)."""
    a = ctx.inst("author")
    tag = f"{uuid.uuid4().hex[:6]}-"         # this plan's own branch names: none an earlier case left
    started = a.call("POST", "/sessions", {"repo": str(a.checkout), "prompt": _prompt(chain, tag), "name": "e2e plan",
                                           "autopilot": False})
    root = (started.get("agent") or {}).get("id") or started.get("id") or (started.get("session") or {}).get("id")
    if not root:
        raise Failed(f"POST /sessions answered without a session id: {_short(started)}")

    def ready():
        rows = ctx.rows("author", "SELECT id, state FROM plans WHERE root_id=? ORDER BY rowid DESC", (root,))
        if not rows or rows[0]["state"] != "open":
            return None
        tasks = ctx.rows("author", "SELECT task_id FROM plan_tasks WHERE plan_id=?", (rows[0]["id"],))
        return rows[0]["id"] if len(tasks) >= len(SPLIT) else None
    ctx.state["root"] = root
    return until("the supervisor to propose the plan and queue its two tasks", ready, PLAN_WAIT, LOOK)


def seed(*, approved: bool = True, owner: str | None = "author", decisions: bool = False, real: bool = False,
         owner_syncs: bool = True, picks: dict | None = None, chain: bool = False) -> Step:
    """The author's plan, shared (org: comment; mate1, mate2: edit) and, with ``approved``, approved by
    the author. ``owner``: who holds it once seeded (the author, as approved; None: the author released
    it, so nobody; a name: the author assigned it to them). ``real``: proposed by a real supervisor that
    queues the split's two tasks (else by a supervisor that runs no process). ``owner_syncs``: the
    author's app syncs once approved (False: it goes offline first, as an app from before ownership)."""
    bits = [("a real supervisor proposes the two-task plan and queues its tasks"
             + (", the second waiting for the first to merge" if chain else "")) if real else
            "the author's session proposes the two-task plan"]
    if decisions:
        bits.append("with one decision")
    bits.append("the author shares it (org: comment; mate1, mate2: edit) and asks for approval")
    if approved:
        bits.append("approves it" + (f" picking {picks}" if picks else "")
                    + (" and their app syncs" if owner_syncs else
                       " after signing it off in the reader, as an app from before ownership; their app goes "
                       "offline before ownership's first sync"))
    if approved and owner is None:
        bits.append("then releases it (nobody owns it)")
    elif approved and owner not in (None, "author"):
        bits.append(f"then assigns it to {owner}")

    def do(ctx: Context) -> str:
        a = ctx.inst("author")
        if real:
            plan_id = _real_plan(ctx, chain)
        else:
            got = ctx.py("author", SEED, {"repo": str(a.checkout), "markdown": f"# {PLAN_TITLE}\n\nTwo one-line "
                         "edits in the test repo.", "sections": SEED_SECTIONS, "split": SEED_SPLIT,
                         "title": PLAN_TITLE, "decisions": SEED_DECISIONS if decisions else None})
            plan_id = got["plan"]
            ctx.state["root"] = got["root"]
        ctx.state["plan"] = plan_id
        _share(ctx, plan_id)
        rev = a.call("GET", f"/plans/{plan_id}")["rev"]
        version = a.call("POST", f"/plans/{plan_id}/versions/ask", {"rev": rev}).get("version") or 1
        ctx.state["version"] = version
        a.call("POST", f"/plans/{plan_id}/sync", {})          # the Library's gate, as the reader's Resend
        if approved:
            if not owner_syncs:
                # Approved before the release (server.md 3.3): the author's sign-off is on the Library, as an
                # app from before ownership signs in the reader, and the owner's ownership sync never came.
                remote = ctx.rows("author", "SELECT remote_rev FROM plan_shares WHERE plan_id=?",
                                  (plan_id,))[0]["remote_rev"]
                a.call("POST", f"/shared-designs/{quote(ctx.doc, safe='')}/sign-offs",
                       {"repo": str(a.checkout), "rev": remote})
            # The person's picks, as the app makes them (client.ts confirmPlan, before Approve): the approve route
            # reads no body, and its verdict starts from these.
            for decision, option in (picks or {}).items():
                a.call("POST", f"/plans/{plan_id}/confirm", {"rev": rev, "decision": decision, "option": option})
            a.call("POST", f"/plans/{plan_id}/versions/{version}/approve", {})
            if not owner_syncs:
                _stopped(ctx, a)
            else:
                a.call("POST", f"/plans/{plan_id}/sync", {})   # the owner's sign-off, and ownership's first sync
                if owner is None:
                    status, got = _press(ctx, "author", "release", {"note": "e2e: unassigned"})
                    _judge(ctx, "author", "release", status, got, OK)
                elif owner != "author":
                    status, got = _press(ctx, "author", "assign", {"to": owner, "expected_owner": "author"})
                    _judge(ctx, "author", "assign", status, got, OK)
        ctx.count_from_here()                # mail and audit counted from here: the seed's own are not the case's
        return f"plan {plan_id} seeded as doc {ctx.doc}"
    return Step("seed: " + "; ".join(bits), do)


# -- checks only some cases need ------------------------------------------------------------------


def _ownership(ctx: Context, name: str = "admin") -> dict:
    return (ctx.view(name).record(ctx.doc).get("design") or {}).get("ownership") or {}


def release_recorded(total: int, *, done_at_least: int = 0, branches_at_least: int = 0) -> Step:
    """The release recorded every worker with work: merged ones in ``done``, unfinished ones as branches
    ``{worker, name, pushed}`` (spec 2.1 ``last_release``), each worker of the ``total`` in the split at
    most once. Every worker ``merged_first`` saw merge and ``still_running`` saw commit is among them; a
    worker stopped before its first commit may be left out (it has no branch). At least ``done_at_least``
    done and ``branches_at_least`` branches."""
    def do(ctx: Context) -> str:
        last = _ownership(ctx).get("last_release") or {}
        done = [w for w in last.get("done") or [] if isinstance(w, str)]
        branches = [b for b in last.get("branches") or [] if isinstance(b, dict)]
        recorded = done + [b.get("worker") for b in branches]
        split = {w["id"] for w in SPLIT[:total]}
        if len(set(recorded)) != len(recorded) or not set(recorded) <= split:
            raise Failed(f"the release recorded workers more than once or outside the split {sorted(split)}: "
                         f"{_short(last)}")
        missing = [w for w in [*(ctx.state.get("merged_workers") or []), *(ctx.state.get("with_work") or [])]
                   if w not in recorded]
        if missing:
            raise Failed(f"the release left out worker(s) {missing} that had merged or committed: {_short(last)}")
        if len(done) < done_at_least or len(branches) < branches_at_least:
            raise Failed(f"the release recorded {len(done)} done and {len(branches)} branches; the case needs at "
                         f"least {done_at_least} done and {branches_at_least} branches: {_short(last)}")
        nameless = [b for b in branches if not b.get("worker") or not b.get("name")]
        if nameless:
            raise Failed(f"recorded branches without a worker or a name: {nameless}")
        ctx.state["done"] = done
        ctx.state["branches"] = [{"worker": b["worker"], "name": b["name"], "pushed": bool(b.get("pushed"))}
                                 for b in branches]
        ctx.state["unpushed"] = [b for b in ctx.state["branches"] if not b["pushed"]]
        return (f"release recorded done {done} and branches "
                f"{[(b['worker'], b['name'], 'pushed' if b['pushed'] else 'not pushed') for b in ctx.state['branches']]}")
    least = "".join([f", at least {done_at_least} merged" if done_at_least else "",
                     f", at least {branches_at_least} with a branch" if branches_at_least else ""])
    return Step(f"the card's last release records each of the {total} workers that merged or committed{least}, "
                "once: merged ones done, the rest with their branch and whether it was pushed", do)


def _brief_of(ctx: Context, who: str) -> str:
    copy = ctx.copy(who)
    if copy is None:
        raise Failed(f"{who} imported nothing")
    rows = ctx.rows(who, "SELECT body FROM inbox WHERE agent_id=? ORDER BY rowid", (copy["root_id"],))
    task = (ctx.rows(who, "SELECT task FROM agents WHERE id=?", (copy["root_id"],)) or [{}])[0].get("task") or ""
    return "\n".join([task, *(r.get("body") or "" for r in rows)])


def brief_names_branches(who: str) -> Step:
    """The supervisor ``who``'s Build started is told, in its first message, which workers are already
    merged and, for each recorded branch, to carry on from it (pushed) or start that worker fresh (not)."""
    def do(ctx: Context) -> str:
        done, branches = ctx.state.get("done"), ctx.state.get("branches")
        if done is None or branches is None:
            raise Failed("no release was recorded in this case to compare the brief with")
        if not done and not branches:
            raise Failed("the release recorded neither merged workers nor branches: nothing to hand on")

        def told() -> list[str] | None:
            brief = _brief_of(ctx, who)
            want = []
            if done:
                want.append("Already merged by the previous builder, so don't assign them again: "
                            + ", ".join(done) + ".")
            for b in branches:
                want.append(f"Worker {b['worker']} was left unfinished on branch {b['name']}: "
                            + ("carry on from it." if b["pushed"] else
                               "it was never pushed, so start that worker fresh."))
            missing = [w for w in want if w not in brief]
            ctx.state["brief_missing"] = missing
            return None if missing else want
        try:
            want = until(f"{who}'s new supervisor's first message", told, QUICK, 2.0)
        except Failed as e:
            raise Failed(f"{e}: its brief lacks {ctx.state['brief_missing']}") from e
        return f"{who}'s new supervisor is told: " + " / ".join(want)
    return Step(f"{who}'s new supervisor's first message names the merged workers as done and, for each recorded "
                "branch, carries on from it or (never pushed) starts that worker fresh", do)


def picks_arrive(who: str, picks: dict) -> Step:
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} imported nothing")
        decision = json.loads((ctx.rows(who, "SELECT decision FROM plans WHERE id=?", (copy["id"],)) or [{}])[0]
                              .get("decision") or "{}")
        if decision.get("picks") != picks:
            raise Failed(f"{who}'s import picked {decision.get('picks')}, not the author's {picks}")
        return f"{who}'s import carries the author's picks {picks}"
    return Step(f"{who}'s imported plan carries the author's picks {picks}", do)


def supervisor_call(who: str, code: str, label: str, expect_ok: bool) -> Step:
    """A call ``who``'s supervisor (or brindle on its behalf) makes on its copy, outside any route."""
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} has no copy of the plan")
        if code is REVISE:          # the Library's head as it was, for revision_reaches_library
            ctx.state["rev_before"] = (ctx.view("author").record(ctx.doc).get("design") or {}).get("rev") or 0
        got = ctx.py(who, code, {"plan": copy["id"], "markdown": f"# {PLAN_TITLE}\n\nRevised.",
                                 "sections": SEED_SECTIONS, "split": SEED_SPLIT})
        if bool(got.get("ok")) != expect_ok:
            raise Failed(f"{who} {label}: expected {'success' if expect_ok else 'a refusal'}, got {got}")
        return f"{who} {label}: {'ok' if expect_ok else 'refused ' + str(got.get('code'))}"
    return Step(f"{who}'s brindle {label}: {'accepted' if expect_ok else 'refused'}", do)


def review_restarted() -> Step:
    """After a revision, everyone's card reads the plan as not approved (the app's ``approved``, ported as
    ``driver._approved``): the new revision needs its review and the owner's sign-off again."""
    # The loop below binds ``name`` before each call, so the lambda reads the person it waits for.
    def do(ctx: Context) -> str:
        def unapproved(name: str):
            record = ctx.view(name).record(ctx.doc)
            return record if not _approved(record) else None
        for name in _people(ctx, EVERYONE):
            record = until(f"{name}'s card to read the revision as not yet approved", lambda: unapproved(name),
                           QUICK, LOOK)
        rev = ((record or {}).get("design") or {}).get("rev")
        return f"everyone's card reads revision {rev} as not yet approved: its review restarted"
    return Step("everyone's card reads the new revision as not yet approved", do)


def revision_reaches_library() -> Step:
    """The Library document's head moves on from where it was just before the revision was sent."""
    def do(ctx: Context) -> str:
        if "rev_before" not in ctx.state:
            raise Failed("no revision was sent in this case")
        before = ctx.state["rev_before"]

        def head():
            rev = (ctx.view("author").record(ctx.doc).get("design") or {}).get("rev") or 0
            return rev if rev > before else None
        rev = until(f"the Library's head to move on from {before}", head, QUICK, 2.0)
        return f"the same document's head moved on ({before} -> {rev})"
    return Step("the revision lands on the same Library document (its head moves on from where it was) and its "
                "review restarts", do)


def handover(who: str, into_busy: bool) -> Step:
    """``who``'s supervisor hands its session over: to a new worktree, or (``into_busy``) into a session
    that already holds its own open plan."""
    def do(ctx: Context) -> str:
        inst = ctx.inst(who)
        payload = {"root": ctx.state["root"], "repo": str(inst.checkout), "branch": f"e2e/handover-{ctx.doc[:6]}"}
        if into_busy:
            other = ctx.py(who, SEED, {"repo": str(inst.checkout), "markdown": "# Another plan\n\nIts own.",
                                       "sections": SEED_SECTIONS, "split": SEED_SPLIT, "title": "Another plan",
                                       "decisions": None})
            dest = ctx.rows(who, "SELECT workspace_id FROM agents WHERE id=?", (other["root"],))[0]["workspace_id"]
            payload["dest"] = dest
            ctx.state["busy_root"] = other["root"]
        got = ctx.py(who, HANDOVER, payload)
        holders = ctx.rows(who, "SELECT root_id, COUNT(*) AS n FROM plans WHERE state IN ('open','approved',"
                                "'building','redirected') GROUP BY root_id HAVING n > 1")
        if holders:
            raise Failed(f"a session holds two plans after the handover: {holders}")
        if ctx.state["plan"] not in got["plans"]:
            raise Failed(f"the plan isn't held by the new supervisor {got['root']}: it holds {got['plans']}")
        if into_busy and got["root"] == ctx.state["busy_root"]:
            raise Failed("the plan was handed into the busy session, which now holds two")
        ctx.state["root"] = got["root"]
        return f"handed over to {got['root']}, which holds the plan"
    where = "a session that already holds its own open plan" if into_busy else "a new worktree"
    return Step(f"{who}'s supervisor hands its session over into {where}: the plan goes with it, and no session "
                "holds two plans", do)


def handover_launch() -> Step:
    """What the handover steps don't run: the supervisor a real handover starts is Claude, not a shell."""
    return covered_by(
        "the new supervisor the handover starts is a real Claude supervisor, given the handover note as its first "
        "message",
        "the case calls the real sessions.handover_to, but with the shell provider, so it starts a plain shell: a "
        "real Claude supervisor reading the note acts on its own, which would make the case's counts of revisions "
        "and local copies depend on what it chose to do",
        "tests/test_session_move.py::test_handover_moves_goal_workers_tasks_and_carries_the_note",
        "tests/test_plan_handover.py::test_after_handover_the_new_supervisor_can_revise_the_plan",
        "tests/test_plan_handover.py::test_a_live_supervisor_takes_the_session_over_unless_both_have_an_open_plan",
        lead="not run end to end")


def no_inconsistency() -> Step:
    """pawdelta-web's scripts/check_plan_ownership.py over the run's database: every plan every case
    made so far, as the server stores it."""
    def do(ctx: Context) -> str:
        got = ctx.run.server.check_consistency()
        if got.get("problems"):
            raise Failed(f"the checker found {len(got['problems'])} problem(s) in {got.get('checked')} plan(s): "
                         + "; ".join(map(str, got["problems"]))[:3000])
        if not got.get("checked"):
            raise Failed("the checker found no plan to check: it isn't reading the run's database")
        return f"pawdelta-web's check_plan_ownership.py: {got['checked']} plan(s) checked, no problem"
    return Step("pawdelta-web's consistency checker (scripts/check_plan_ownership.py), run over the run's database "
                "with every plan the run made, reports nothing", do)


# -- counting what each action left behind ---------------------------------------------------------


def notices(who: str, kind: str, count: int) -> Step:
    """``who``'s Inbox feed on the server holds exactly ``count`` ``kind`` notices about this plan."""
    def do(ctx: Context) -> str:
        name = _who(ctx, who)
        if count:
            until(f"{count} '{kind}' notice(s) for {name}",
                  lambda: len([i for i in _feed(ctx, name) if i["kind"] == kind]) >= count, QUICK, 2.0)
        got = [i for i in _feed(ctx, name) if i["kind"] == kind]
        if len(got) != count:
            raise Failed(f"{name}'s Inbox feed holds {len(got)} '{kind}' notices about the plan, not {count}")
        return f"{name}: {count} '{kind}' notice(s)"
    return Step(f"{who}'s Inbox holds exactly {count} '{kind}' notice{'' if count == 1 else 's'} about the plan", do)


# How long a repeated press is watched for a second notice: the Library writes notices just after it answers
# (deferred.best_effort), in the same process, so a notice from the repeat lands well inside this.
REPEAT_WATCH = 5.0


def notified(who: str, kind: str) -> Step:
    """``who`` gets a ``kind`` notice about this plan (their one ownership item for it is of ``kind`` and
    unread), which is then marked read, so ``not_notified_again`` can see whether a repeat tells them again."""
    def do(ctx: Context) -> str:
        name = _who(ctx, who)
        got = until(f"a '{kind}' notice for {name}",
                    lambda: [i for i in _feed(ctx, name) if i["kind"] == kind and not i.get("read")], QUICK, 2.0)
        status, reply = ctx.run.server.api("POST", "/me/inbox/read", name, {"item_keys": [got[0]["item_key"]]})
        if status != 200:
            raise Failed(f"marking {name}'s Inbox read: HTTP {status} {_short(reply)}")
        return f"{name} told ({kind}); marked read"
    return Step(f"{who} gets a '{kind}' notice about the plan (then marked read)", do)


def not_notified_again(who: str) -> Step:
    """The repeated press told ``who`` nothing more: their ownership item for this plan stays read for
    ``REPEAT_WATCH`` seconds after it answered (the server keeps one item per person and plan, which any
    new notice makes unread again)."""
    def do(ctx: Context) -> str:
        name = _who(ctx, who)
        end = time.monotonic() + REPEAT_WATCH
        while True:
            fresh = [i for i in _feed(ctx, name) if not i.get("read")]
            if fresh:
                raise Failed(f"the repeat told {name} again: {_short(fresh)}")
            if time.monotonic() > end:
                return f"{name} told nothing more by the repeat"
            pause(1.0)
    return Step(f"the repeat tells {who} nothing more", do)


def local_copies(who: str, count: int) -> Step:
    """``who``'s machine holds exactly ``count`` local plans linked to this document."""
    def do(ctx: Context) -> str:
        rows = ctx.rows(who, "SELECT id, state FROM plans WHERE library_doc_id=? OR json_extract(origin, '$.doc_id')=?",
                        (ctx.doc, ctx.doc))
        if len(rows) != count:
            raise Failed(f"{who}'s machine holds {len(rows)} local plans for the document, not {count}: {rows}")
        return f"{who}: {count} local plan(s) for the document"
    return Step(f"{who}'s machine holds exactly {count} local plan{'' if count == 1 else 's'} for the document", do)


def _owner_now(ctx: Context) -> tuple[str | None, str | None]:
    o = _ownership(ctx)
    return ctx.name_of((o.get("owner") or {}).get("id")), ctx.name_of(((o.get("build") or {}).get("by") or {}).get("id"))


def settle(owner: str | None) -> Step:
    """Between race pairs: whoever owns the plan releases it (stopping any workers, pushing nothing),
    then ``owner`` (None: nobody) takes it. Each step answered 200."""
    def do(ctx: Context) -> str:
        holder, _ = _owner_now(ctx)
        if holder is not None:
            status, got = _press(ctx, holder, "release", {"expected_owner": holder, "stop_workers": True,
                                                          "push": False, "note": "e2e: next pair"})
            _judge(ctx, holder, "release", status, got, OK)
        if owner is not None:
            status, got = _press(ctx, owner, "take", {})
            _judge(ctx, owner, "take", status, got, OK)
        until("the card to settle", lambda: _owner_now(ctx) == (owner, None) or None, QUICK, 2.0)
        return f"settled: owner {owner or 'nobody'}, no build"
    return Step(f"between pairs: the plan is released and {'left unassigned' if owner is None else owner + ' takes it'}",
                do)


def pair(first: tuple, second: tuple, expect: str, *, holder: str | None = None, owner=ANY, builder=ANY,
         told: tuple[str, str] | None = None) -> Step:
    """One race pair of spec 5.4, in one order: both presses are read from the same card (as two people
    looking at it at once), ``first`` lands, then ``second`` is sent with the body its stale card gave it
    and answers ``expect`` (OK, or a refusal code naming ``holder``). Then the card shows ``owner`` and
    ``builder``, and ``told`` = (person, kind) got such a notice from this pair. The server keeps one
    ownership item per person and plan, which each notice makes newest and unread again (so a second
    notice of a kind adds no item): it is marked read first, and told means it is unread again, of ``kind``."""
    def do(ctx: Context) -> str:
        (w1, a1, b1), (w2, a2, b2) = first, second
        bodies = [_body(ctx, w1, b1), _body(ctx, w2, b2)]           # both cards read before either lands
        if told:
            keys = [i["item_key"] for i in _feed(ctx, told[0])]
            if keys:
                status, got = ctx.run.server.api("POST", "/me/inbox/read", told[0], {"item_keys": keys})
                if status != 200:
                    raise Failed(f"marking {told[0]}'s Inbox read: HTTP {status} {_short(got)}")
        path = "/library/designs/{}/ownership/{}"
        status, got = ctx.inst(w1).try_call("POST", path.format(quote(ctx.doc, safe=""), a1), bodies[0])
        out = [_judge(ctx, w1, a1, status, got, OK)]
        status, got = ctx.inst(w2).try_call("POST", path.format(quote(ctx.doc, safe=""), a2), bodies[1])
        out.append(_judge(ctx, w2, a2, status, got, expect, holder))
        if expect != OK:
            ctx.state.setdefault("losers", []).append((w2, expect))
        want = (None if owner is ANY else owner, None if builder is ANY else builder)

        def shows():
            now = _owner_now(ctx)
            return now if ((owner is ANY or now[0] == want[0]) and (builder is ANY or now[1] == want[1])) else None
        try:
            until("the card to show the pair's outcome", shows, QUICK, 2.0)
        except Failed as e:
            raise Failed(f"{e}: owner and builder are {_owner_now(ctx)}") from e
        if told:
            until(f"{told[0]} to be told ({told[1]})", lambda: [i for i in _feed(ctx, told[0])
                                                                 if i["kind"] == told[1] and not i.get("read")] or None,
                  QUICK, 2.0)
            out.append(f"{told[0]} told ({told[1]})")
        return "; ".join(out)
    (w1, a1, _), (w2, a2, _) = first, second
    then = "goes through" if expect == OK else f"is refused {expect}" + (f" naming {holder}" if holder else "")
    shown = "".join([f"; owner {owner or 'nobody'}" if owner is not ANY else "",
                     f", builder {builder or 'nobody'}" if builder is not ANY else "",
                     f"; {told[0]} is told ({told[1]})" if told else ""])
    return Step(f"{w1} presses {a1}, then {w2} presses {a2} from the same card: {w2}'s {then}{shown}", do)


# -- interruptions, driven from outside brindle (the wire to the Library, stopping a daemon) ---------


def fault(who: str, method: str, path: str, action: str, count: int | None = 1) -> Step:
    """Arm ``who``'s wire to the Library: the next ``count`` (None: every) ``method`` request whose path
    matches ``path`` is ``drop_reply`` (handled by the server, the answer never reaches brindle) or
    ``refuse`` (never reaches the server). Disarmed when the case ends."""
    def do(ctx: Context) -> str:
        wire = ctx.inst(who).wire
        wire.arm(method, path, action, count)
        ctx.undo(f"disarm {who}'s wire", wire.disarm)
        return f"{who}'s wire armed: {action} {method} {path}"
    n = "every" if count is None else "the next" if count == 1 else f"the next {count}"
    effect = ("is handled by the Library but its answer is lost on the way back" if action == "drop_reply"
              else "never reaches the Library")
    return Step(f"{n} {method} {path} from {who}'s brindle {effect}", do)


def unfault(who: str) -> Step:
    def do(ctx: Context) -> str:
        ctx.inst(who).wire.disarm()
        return f"{who}'s wire passes everything again"
    return Step(f"{who}'s wire to the Library passes everything again", do)


def fired(who: str, at_least: int = 1, within: float = QUICK) -> Step:
    """The armed fault has met ``at_least`` requests (waited for, as brindle sends on its own schedule)."""
    def do(ctx: Context) -> str:
        wire = ctx.inst(who).wire
        until(f"{who}'s brindle to send the request the fault waits for", lambda: len(wire.fired) >= at_least,
              within, 1.0)
        return f"the fault met {[(m, p) for m, p, _ in wire.fired]}"
    return Step(f"{who}'s brindle sends the request the fault is armed for", do)


def press_fails(who: str, action: str, **body) -> Step:
    """``who`` presses ``action`` and the press fails (the wire lost its answer): not 200."""
    def do(ctx: Context) -> str:
        status, got = _press(ctx, who, action, body)
        if status == 200:
            raise Failed(f"{who}'s {action} answered 200 though its Library answer was lost: {_short(got)}")
        return f"{who}'s {action} failed as the connection dropped (HTTP {status} {_code(got)})"
    return Step(f"{who} presses {action}{_describe(body)}: it fails, as the Library's answer never arrives", do)


def build_state(state: str | None, by: str | None = None) -> Step:
    """The card's build is in ``state`` (claimed, building, shipped; None: no build), held by ``by``."""
    def do(ctx: Context) -> str:
        def now():
            build = _ownership(ctx).get("build") or None
            got = (build or {}).get("state") if build else None
            who = ctx.name_of(((build or {}).get("by") or {}).get("id"))
            return (got, who) if got == state and (by is None or who == by) else None
        try:
            until(f"the card's build to be {state}", now, QUICK, 2.0)
        except Failed as e:
            raise Failed(f"{e}: it is {_short(_ownership(ctx).get('build'))}") from e
        return f"the card's build: {state or 'none'}" + (f", held by {by}" if by else "")
    return Step(f"the card's build is {state or 'gone'}" + (f", held by {by}" if by else ""), do)


def covered_by(step: str, why: str, *tests: str, lead: str = "not reachable from outside brindle") -> Step:
    """A step of the use case the harness cannot interrupt from outside (or, as ``lead`` says, does not
    run end to end): said in the report, with the deterministic unit tests that cover exactly that step
    (each checked to exist)."""
    def do(ctx: Context) -> str:
        import re

        from common import BRINDLE_ROOT

        missing = []
        for t in tests:
            path, _, name = t.partition("::")
            fn = re.sub(r"\[.*\]$", "", name)
            text = (BRINDLE_ROOT / path).read_text() if (BRINDLE_ROOT / path).is_file() else ""
            if f"def {fn}(" not in text:
                missing.append(t)
        if missing:
            raise Failed(f"the unit tests named for '{step}' don't exist: {missing}")
        return f"not shown end to end: {step} ({why}); covered by {', '.join(tests)}"
    return Step(f"(end to end: {lead}: {step}; {why}; the unit tests {', '.join(tests)} cover it)", do)


def ownership_cases() -> list[Case]:
    """Spec section 6's 41 use cases, numbered as there."""
    c = []

    def case(n: int, slug: str, title: str, *steps: Step, cost: str = CHEAP, needs: tuple = ()) -> None:
        c.append(Case(f"uc{n:02d}-{slug}", title, steps=list(steps), cost=cost, needs=needs))

    case(1, "take", "Teammate takes an unassigned plan; card stays; author told; nothing local",
         seed(owner=None),
         sees(EVERYONE, column="approved", owner=None),
         act("mate1", "take"),
         sees(EVERYONE, column="approved", owner="mate1"),
         sees("author", inbox="plan_taken"),
         sees("mate1", inbox=None, local=NONE),
         no_mail(),
         audited("taken", 1, {"owner": "mate1"}))
    case(2, "take-race", "Two take at once: one owns, the other told who",
         seed(owner=None),
         race(("mate1", "take", {}), ("mate2", "take", {}), "taken"),
         sees(EVERYONE, column="approved", owner=WINNER),
         sees(LOSER, local=NONE, inbox=None),
         sees("author", inbox="plan_taken"),
         audited("taken", 1),
         audited("ownership_refused", 1, {"code": "taken", "holder": WINNER}))
    case(3, "assign", "Assign to another: owner at once, Inbox and email, \"assigned by\"",
         seed(),
         act("author", "assign", to="mate1", expected_owner="author"),
         sees(EVERYONE, column="approved", owner="mate1", assigned_by="author"),
         sees("mate1", inbox="plan_assigned", local=NONE),
         mailed("mate1"),
         sees("author", inbox=None),
         local("author", "sync"),
         sees("author", local="taken"),
         audited("assigned", 1, {"to": "mate1", "from": "author"}))
    case(4, "assign-commenter", "Assigned to someone with comment access, who builds it",
         seed(),
         act("author", "assign", to="commenter", expected_owner="author"),
         sees("commenter", owner="commenter", inbox="plan_assigned"),
         mailed("commenter"),
         act("commenter", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="commenter", builder="commenter"),
         sees("commenter", local="approved"),
         audited("build_claimed", 1), cost=WORKERS)
    case(5, "assign-self", "Assign to oneself",
         seed(owner=None),
         act("mate1", "assign", to="mate1"),
         sees(EVERYONE, column="approved", owner="mate1", assigned_by="mate1"),
         sees("mate1", inbox=None, local=NONE),
         sees("author", inbox="plan_moved"),
         no_mail(),
         audited("assigned", 1, {"to": "mate1"}))
    case(6, "reassign", "Reassign an unbuilt plan: old and new owner told",
         seed(owner="mate1"),
         # By an editor who is neither owner: the author's assign of a plan someone else owns is 403 forbidden
         # (pawdelta-web docs/design/plan-ownership/server.md 5.1, assign, row Auth, column O).
         act("mate2", "assign", to="commenter", expected_owner="mate1"),
         sees(EVERYONE, owner="commenter", assigned_by="mate2"),
         sees("mate1", inbox="plan_moved"),
         sees("commenter", inbox="plan_assigned"),
         mailed("commenter"),
         audited("assigned", 1, {"to": "commenter", "from": "mate1"}))
    case(7, "comment-access", "Comment access: no actions offered; each refused if called",
         seed(),
         sees("commenter", column="approved", owner="author", can=()),
         act("commenter", "take", "forbidden"),
         act("commenter", "assign", "forbidden", to="commenter"),
         act("commenter", "release", "forbidden"),
         act("commenter", "build", "forbidden", rev=CARD),
         sees(EVERYONE, owner="author"),
         sees("commenter", local=NONE),
         audited("ownership_refused", 0))
    case(8, "not-approved", "Not approved: no take, assign, build",
         seed(approved=False),
         sees(EVERYONE, column="in-review", owner="author"),
         sees("mate1", can=()),
         act("mate1", "take", "not_approved"),
         act("mate1", "assign", "not_approved", to="mate1"),
         act("mate1", "build", "not_approved", rev=CARD),
         sees("mate1", local=NONE))
    case(9, "release", "Owner releases unbuilt plan: unassigned, not back to author",
         seed(),
         act("author", "release", expected_owner="author", note="e2e: someone else should"),
         sees(EVERYONE, column="approved", owner=None),
         sees("mate1", can=("assign", "build", "take")),
         sees(("mate1", "mate2"), inbox=None),
         no_mail(),
         audited("released", 1, {"from": "author"}))
    case(10, "release-others", "Teammate releases someone else's unbuilt plan: owner told",
         seed(owner="mate1"),
         act("mate2", "release", expected_owner="mate1", note="e2e: mate1 is away"),
         sees(EVERYONE, column="approved", owner=None),
         sees("mate1", inbox="plan_released"),
         sees("author", inbox="plan_released"),
         no_mail(),                       # a release tells in the Inbox only: the spec promises email on assign alone
         audited("released", 1, {"from": "mate1"}))
    case(11, "build-started", "Build started: teammate's release, reassign, Build refused",
         seed(),
         local("author", "build"),
         sees(EVERYONE, column="building", owner="author", builder="author"),
         act("mate1", "release", "forbidden", expected_owner="author"),
         act("mate1", "assign", "forbidden", to="mate1", expected_owner="author"),
         act("mate2", "build", "claimed", holder="author", rev=CARD),
         sees(EVERYONE, owner="author", builder="author"),
         sees(("mate1", "mate2"), local=NONE),
         audited("ownership_refused", 1, {"code": "claimed"}))
    case(12, "release-build", "Owner releases a build: refused while running; done and branches recorded",
         seed(real=True),
         local("author", "build"),
         sees("author", column="building", builder="author", within=BUILD_WAIT),
         still_running("author", 1),
         act("author", "release", "task_running", expected_owner="author"),
         mid_edit("author"),
         act("author", "release", expected_owner="author", stop_workers=True, push=True, note="e2e: handing on"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         release_recorded(len(SPLIT)),
         edit_kept("author"),
         audited("released", 1), cost=WORKERS)
    case(13, "next-builder", "Next builder: merged workers arrive done; branches reach supervisor",
         # The second worker waits for the first to merge, so once that merge lands it is at work for
         # minutes: the release lands between them, with one done and one on its branch.
         seed(real=True, chain=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         merged_first("author", 1),
         still_running("author", 1),
         act("author", "release", expected_owner="author", stop_workers=True, push=True, note="e2e: handing on"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         release_recorded(len(SPLIT), done_at_least=1, branches_at_least=1),
         audited("released", 1, {"from": "author"}),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved", inbox=None),
         sees("author", inbox="plan_moved"),
         audited("build_claimed", 1, {"actor": "mate1"}),
         brief_names_branches("mate1"),
         done_on_copy("mate1"),
         local_copies("mate1", 1), cost=WORKERS)
    case(14, "admin-release", "Admin release with reason: owner told, audited; non-admin refused",
         seed(owner="mate1"),
         act("mate2", "admin-release", "forbidden", reason="e2e: not an admin"),
         act("admin", "admin-release", expected_owner="mate1", reason="e2e: mate1 left the team"),
         sees(EVERYONE, column="approved", owner=None),
         sees("mate1", inbox="plan_admin_released"),
         sees("author", inbox="plan_admin_released"),
         no_mail(),                       # as uc10: told in the Inbox, no email
         audited("admin_released", 1, {"from": "mate1"}))
    case(15, "owner-builds", "Owner presses Build: claim, import approved, new session, Building, linked task starts",
         seed(owner="mate1"),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         check("mate1's Build started a new session whose supervisor queues and starts the split's tasks",
               lambda ctx: _tasks_start(ctx, "mate1")),
         audited("build_claimed", 1), cost=WORKERS)
    case(16, "build-unassigned", "Build on an unassigned plan: owner and builder in one step",
         seed(owner=None),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("author", inbox="plan_moved"),
         audited("build_claimed", 1),
         audited("taken", 0), cost=WORKERS)
    case(17, "build-others", "Build on another's unbuilt plan: ownership moves, previous owner told",
         seed(owner="mate1"),
         act("mate2", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate2", builder="mate2"),
         sees("mate1", inbox="plan_moved"),
         sees("author", inbox="plan_moved"),
         audited("build_claimed", 1, {"from": "mate1"}), cost=WORKERS)
    case(18, "build-race", "Two press Build: one builds, the other told",
         seed(owner=None),
         race(("mate1", "build", {"rev": CARD}), ("mate2", "build", {"rev": CARD}), "claimed"),
         sees(EVERYONE, column="building", owner=WINNER, builder=WINNER),
         sees(WINNER, local="approved"),
         sees(LOSER, local=NONE),
         audited("build_claimed", 1),
         audited("ownership_refused", 1, {"code": "claimed"}), cost=WORKERS)
    case(19, "author-builds", "Author builds own shared plan on its machine: local copy, claim made",
         seed(),
         local("author", "build"),
         sees(EVERYONE, column="building", owner="author", builder="author"),
         sees(EDITORS, local=NONE),
         audited("build_claimed", 1))
    case(20, "no-checkout", "Build without a checkout: stops locally, claims nothing",
         seed(owner=None),
         checkout_away("mate1"),
         act("mate1", "build", "not_cloned", rev=CARD),
         checkout_away("mate1", away=False),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         sees("mate1", local=NONE),
         audited("build_claimed", 0))
    claim = r"/design/ownership/build$"
    case(21, "import-fails", "Import fails after claim: \"claimed, not started\"; Build again and release both work",
         seed(owner=None),
         # The nearest interruption reachable from outside brindle: the claim's answer is lost on the wire, so
         # the Library holds mate1's claim and mate1's brindle imported nothing, as when the import fails.
         fault("mate1", "POST", claim, "drop_reply"),
         press_fails("mate1", "build", rev=CARD),
         build_state("claimed", by="mate1"),
         sees(EVERYONE, owner="mate1", builder="mate1"),
         sees("mate1", local=NONE),
         act("mate1", "build", rev=CARD),               # Build again: the repeat, no second claim; imports now
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         local_copies("mate1", 1),
         audited("build_claimed", 1, {"actor": "mate1"}),
         act("mate1", "release", expected_owner="mate1", stop_workers=True, push=False, note="e2e: next"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         # And release from "claimed, not started" works too.
         fault("mate2", "POST", claim, "drop_reply"),
         press_fails("mate2", "build", rev=CARD),
         build_state("claimed", by="mate2"),
         sees("mate2", local=NONE),
         act("mate2", "release", expected_owner="mate2", note="e2e: given up before it started"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         sees("mate2", local=NONE),
         audited("build_claimed", 2),
         audited("released", 2),
         covered_by("the import itself failing after the claim landed (import_plan raising)",
                    "the claim and the import run in one request with no call on the wire between them",
                    "tests/test_plan_take.py::test_a_build_stopped_between_steps_resumes_without_a_second_claim_or_"
                    "session[import_plan]",
                    "tests/test_plan_take.py::test_a_build_stopped_after_its_claim_is_resumed_by_the_next_sync"
                    "[import_plan]"), cost=WORKERS)
    case(22, "assign-running", "Owner of a running build assigns it on: card back to Approved; assignee builds",
         seed(real=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         act("author", "assign", to="mate1", expected_owner="author", stop_workers=True, push=True),
         sees(EVERYONE, column="approved", owner="mate1", assigned_by="author", builder=None),
         sees("mate1", inbox="plan_assigned", local=NONE),
         mailed("mate1"),
         audited("assigned", 1, {"to": "mate1", "from": "author", "build_given_up": True}),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         local_copies("mate1", 1),
         audited("build_claimed", 1, {"actor": "mate1"}), cost=WORKERS)
    case(23, "teammate-shipped", "Second person's board: claimed, merged count, Shipped",
         check("mate1's board shows the plan baseline-build shipped as Shipped, with both workers merged",
               _teammate_shipped), cost=WORKERS, needs=("baseline-build",))
    case(24, "lost-plan-writes", "A machine that lost the plan publishes progress or a revision: refused",
         seed(),
         act("author", "assign", to="mate1", expected_owner="author"),
         supervisor_call("author", PROGRESS, "publishes build progress for its old copy", expect_ok=False),
         supervisor_call("author", REVISE, "publishes a revision of its old copy", expect_ok=False),
         sees(EVERYONE, owner="mate1"))
    case(25, "owner-revises", "Owner who is not the author revises after Build: same document, review restarts",
         seed(owner="mate1"),
         act("mate1", "build", rev=CARD),
         sees("mate1", local="approved"),
         audited("build_claimed", 1, {"actor": "mate1"}),
         # A building plan takes a revision once a new draft is open (plans.propose holds only an open plan;
         # plans.start_draft pauses the building version): mate1 presses Revise, the builder session writes the
         # revision into the draft, and mate1 asks for approval of it, which restarts the review.
         local("mate1", "draft"),
         supervisor_call("mate1", REVISE, "publishes a revision from mate1's builder session", expect_ok=True),
         local("mate1", "ask"),
         revision_reaches_library(),
         # The claim stands whatever later revisions do (spec 2.1), so the card stays in Building (the app's
         # stageOf: a build on the Library is Building); the review that restarts is the revision's approval.
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         review_restarted(),
         local_copies("mate1", 1),
         audited("revised", 1, {"actor": "mate1"}), cost=WORKERS)
    case(26, "never-shared", "A never-shared plan behaves as before",
         check("the author's session proposes a plan, asks for and gives approval, never sharing it: no Library "
               "document, no ownership, approved locally", _never_shared))
    case(27, "authors-copy", "Author's copy after a change of owner: readable, not approvable or buildable",
         seed(owner="mate1"),
         local("author", "sync"),
         sees("author", local="taken", owner="mate1"),
         local("author", "read"),
         local("author", "approve", REFUSED),
         local("author", "build", REFUSED))
    case(28, "author-offline", "Author offline while the plan changes hands: cannot build; `taken` at sync",
         seed(owner=None),
         stop("author"),
         act("mate1", "take"),
         start("author"),
         local("author", "build", REFUSED),
         local("author", "sync"),
         sees("author", local="taken", owner="mate1", inbox="plan_taken"))
    case(29, "handover", "Handover carries its plan: new supervisor can revise it",
         seed(approved=False),
         handover("author", into_busy=False),
         supervisor_call("author", REVISE, "publishes a revision from the new supervisor", expect_ok=True),
         revision_reaches_library(),
         local_copies("author", 1),
         handover_launch())
    case(30, "pre-release-lock", "Pre-release approved plan locked until owner's app syncs; admin release unlocks",
         seed(owner_syncs=False),
         act("mate1", "take", "awaiting_owner_sync"),
         act("admin", "admin-release", reason="e2e: the author's app is gone"),
         sees(("mate1", "mate2", "commenter", "admin"), owner=None),   # the author's brindle is stopped
         act("mate1", "take"),
         start("author"),
         sees("author", owner="mate1"),
         audited("ownership_refused", 1, {"code": "awaiting_owner_sync"}))
    case(31, "old-app-write", "Old app's write to a plan it no longer owns: refused",
         seed(owner="mate1"),
         check("the author's account writes the design as an app from before ownership does (a direct design "
               "revision, no ownership route): refused", _old_app_write),
         sees(EVERYONE, owner="mate1"))
    case(32, "removed-member", "Removed member: unbuilt plan released by teammate; building plan by admin; still author",
         seed(owner="mate1"),
         check("the admin deactivates mate1's membership", lambda ctx: _membership(ctx, "mate1", "deactivate")),
         act("mate2", "release", expected_owner="mate1", note="e2e: mate1 left"),
         sees(("author", "mate2", "commenter", "admin"), column="approved", owner=None),
         notices("author", "plan_released", 1),
         audited("released", 1, {"from": "mate1", "actor": "mate2"}),
         act("mate2", "build", rev=CARD),
         sees(("author", "mate2", "admin"), column="building", owner="mate2", builder="mate2"),
         sees("mate2", local="approved"),
         audited("build_claimed", 1, {"actor": "mate2"}),
         check("the admin deactivates mate2's membership while mate2 builds",
               lambda ctx: _membership(ctx, "mate2", "deactivate")),
         act("admin", "admin-release", expected_owner="mate2", reason="e2e: mate2 left"),
         sees(("author", "admin", "commenter"), column="approved", owner=None, builder=None),
         notices("author", "plan_admin_released", 1),
         audited("admin_released", 1, {"from": "mate2", "actor": "admin"}),
         sees("author", local="taken"),
         local_copies("mate1", 0),
         check("the card still names the author as its author",
               lambda ctx: _author_is(ctx, "author")),
         signed_out_presses("mate1", "take"),
         check("mate1 and mate2 are active members again", lambda ctx: _membership(ctx, EDITORS, "reactivate")),
         cost=WORKERS)
    case(33, "audit", "Audit: one entry per owner or claim change and per refused race",
         seed(owner=None),
         act("mate1", "take"),
         act("mate1", "assign", to="mate2", expected_owner="mate1"),
         act("mate1", "take", "taken", holder="mate2"),
         act("mate2", "release", expected_owner="mate2"),
         audited("taken", 1),
         audited("assigned", 1),
         audited("released", 1, {"actor": "mate2"}),        # the seed's own release is the author's
         audited("ownership_refused", 1, {"code": "taken"}))
    case(34, "twice", "Each action sent twice: one audit entry, notice, email",
         seed(owner=None),
         # Each person has one ownership item per plan, which a notice makes newest and unread: each first press's
         # notice is seen and marked read, and the repeat must leave it read.
         act("mate1", "take"),
         notified("author", "plan_taken"),
         act("mate1", "take"),                                    # owner takes again: 200, nothing written
         not_notified_again("author"),
         sees(EVERYONE, column="approved", owner="mate1"),
         act("mate1", "assign", to="mate2", expected_owner="mate1"),
         notified("mate2", "plan_assigned"),
         act("mate1", "assign", to="mate2", expected_owner="mate1"),   # to the acting owner again
         not_notified_again("mate2"),
         sees(EVERYONE, owner="mate2", assigned_by="mate1"),
         mailed("mate2", count=1),
         act("admin", "admin-release", expected_owner="mate2", reason="e2e: twice"),
         notified("mate2", "plan_admin_released"),
         act("admin", "admin-release", expected_owner="mate2", reason="e2e: twice"),   # still unassigned
         not_notified_again("mate2"),
         sees(EVERYONE, column="approved", owner=None),
         act("mate1", "build", rev=CARD),
         act("mate1", "build", rev=CARD),                          # build.by at build.rev: one claim, one import
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         local_copies("mate1", 1),
         act("mate1", "release", expected_owner="mate1", stop_workers=True, push=False, note="e2e: twice"),
         notified("author", "plan_released"),
         act("mate1", "release", expected_owner="mate1", stop_workers=True, push=False, note="e2e: twice"),
         not_notified_again("author"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         audited("taken", 1),
         audited("assigned", 1),
         audited("admin_released", 1),
         audited("build_claimed", 1),
         audited("released", 1, {"actor": "mate1"}),        # the seed's own release is the author's
         mailed("mate2", count=1),
         local_copies("mate1", 1), cost=WORKERS)
    progress = r"/design/ownership/progress$"
    case(35, "stopped", "brindle stopped after each Build step and after a release: recovers per 5.3",
         seed(owner="mate1"),
         # Release of an unbuilt plan, then brindle stops and starts: nothing to finish.
         act("mate1", "release", expected_owner="mate1", note="e2e: stop after a release"),
         stop("mate1"),
         start("mate1"),
         sees(EVERYONE, column="approved", owner=None),
         sees("mate1", local=NONE),
         # Claim, reply lost: the Library holds the claim and brindle stops before it learns of it. Nothing is
         # local yet, so (spec 5.3) brindle back starts no session by itself: the card stays "claimed, not
         # started" until mate1 presses Build again, which resumes it: the repeat, one claim.
         fault("mate1", "POST", claim, "drop_reply"),
         press_fails("mate1", "build", rev=CARD),
         build_state("claimed", by="mate1"),
         stop("mate1"),
         # Armed before the Build resumes, so no progress can land before brindle is stopped below.
         fault("mate1", "PUT", progress, "refuse", count=None),
         start("mate1"),
         sees("mate1", local=NONE),
         local_copies("mate1", 0),
         check("mate1's brindle starts no builder session by itself", lambda ctx: _no_builder(ctx, "mate1")),
         build_state("claimed", by="mate1"),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         local_copies("mate1", 1),
         audited("build_claimed", 1),
         covered_by("a Build stopped after its claim but before its supervisor row, during the import, or before "
                    "the first message",
                    "the claim's answer, the supervisor row, the import and the brief are one request on the daemon "
                    "with no call on the wire between them, so nothing outside brindle can stop it at one of them",
                    "tests/test_plan_take.py::test_a_build_stopped_between_steps_resumes_without_a_second_claim_or_"
                    "session[_start_session]",
                    "tests/test_plan_take.py::test_a_build_stopped_between_steps_resumes_without_a_second_claim_or_"
                    "session[import_plan]",
                    "tests/test_plan_take.py::test_a_build_stopped_between_steps_resumes_without_a_second_claim_or_"
                    "session[_brief]",
                    "tests/test_plan_take.py::test_a_build_stopped_after_its_claim_is_resumed_by_the_next_sync",
                    "tests/test_plan_take.py::test_a_build_stopped_before_its_supervisor_waits_for_the_person_to_"
                    "press_build"),
         # First message sent, before the first progress: every progress PUT has been refused on the wire
         # since before the Build, so none lands before brindle stops; started again, progress is published.
         check("mate1's builder session has its first message", lambda ctx: _briefed(ctx, "mate1")),
         build_state("claimed", by="mate1"),
         fired("mate1", 1, within=BUILD_WAIT),
         stop("mate1"),
         check("no progress reached the Library while brindle was down", lambda ctx: _progress(ctx, False)),
         unfault("mate1"),
         start("mate1"),
         check("started again, mate1's brindle publishes the build's progress", lambda ctx: _progress(ctx, True)),
         # Server release before the local plan is marked: the release's answer is lost and brindle stops;
         # started again, Release again answers 200 (the repeat) and marks the local plan.
         fault("mate1", "POST", r"/design/ownership/release$", "drop_reply"),
         press_fails("mate1", "release", expected_owner="mate1", stop_workers=True, push=False,
                     note="e2e: stop mid-release"),
         stop("mate1"),
         unfault("mate1"),
         start("mate1"),
         sees(("author", "admin"), column="approved", owner=None, builder=None),
         act("mate1", "release", expected_owner="mate1", stop_workers=True, push=False, note="e2e: stop mid-release"),
         check("mate1's copy is no longer live (marked released)", lambda ctx: _not_live(ctx, "mate1")),
         audited("released", 2),
         covered_by("a release stopped while stopping workers, or while gathering and pushing branches",
                    "both happen inside the one release request before anything is sent to the Library",
                    "tests/test_plan_taken.py::test_a_release_stopped_between_steps_is_finished_by_releasing_again",
                    "tests/test_plan_taken.py::test_a_release_that_stops_a_worker_and_then_stops_names_its_branch_"
                    "when_repeated"), cost=WORKERS)
    case(36, "race-pairs", "Each race pair of spec 5.4 on the real database, both orders",
         seed(owner=None),
         # No build of a pair can ship or report its workers, however fast they go: the Library hears no
         # progress from the builders in this case. The pairs are judged on claims and owners alone.
         fault("mate1", "PUT", progress, "refuse", count=None),
         fault("mate2", "PUT", progress, "refuse", count=None),
         # take + take, build + build: at the same moment, each order
         race(("mate1", "take", {}), ("mate2", "take", {}), "taken"),
         settle(None),
         race(("mate2", "take", {}), ("mate1", "take", {}), "taken"),
         settle(None),
         race(("mate1", "build", {"rev": CARD}), ("mate2", "build", {"rev": CARD}), "claimed"),
         settle(None),
         race(("mate2", "build", {"rev": CARD}), ("mate1", "build", {"rev": CARD}), "claimed"),
         settle(None),
         # build, then take / take, then build (unassigned)
         pair(("mate1", "build", {"rev": CARD}), ("mate2", "take", {}), "claimed", holder="mate1",
              owner="mate1", builder="mate1"),
         settle(None),
         pair(("mate1", "take", {}), ("mate2", "build", {"rev": CARD}), OK, owner="mate2", builder="mate2",
              told=("mate1", "plan_moved")),
         settle(None),
         # take, then assign / assign, then take (unassigned: the assign names no owner)
         pair(("mate1", "take", {}), ("mate2", "assign", {"to": "mate2"}), OK, owner="mate2"),
         settle(None),
         pair(("mate2", "assign", {"to": "mate2"}), ("mate1", "take", {}), "taken", holder="mate2", owner="mate2"),
         settle("mate1"),
         # build, then release / release, then build (owned by mate1)
         pair(("mate1", "build", {"rev": CARD}), ("mate2", "release", {"expected_owner": "mate1"}), "forbidden",
              owner="mate1", builder="mate1"),
         settle("mate1"),
         pair(("mate1", "release", {"expected_owner": "mate1"}), ("mate2", "build", {"rev": CARD}), OK,
              owner="mate2", builder="mate2"),
         settle("mate1"),
         # build, then assign / assign, then build (owned by mate1)
         pair(("mate1", "build", {"rev": CARD}), ("mate2", "assign", {"to": "mate2", "expected_owner": "mate1"}),
              "forbidden", owner="mate1", builder="mate1"),
         settle("mate1"),
         pair(("mate1", "assign", {"to": "author", "expected_owner": "mate1"}), ("mate2", "build", {"rev": CARD}), OK,
              owner="mate2", builder="mate2", told=("author", "plan_moved")),
         settle("mate1"),
         # admin release, then build / build, then admin release (owned by mate1)
         pair(("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}),
              ("mate1", "build", {"rev": CARD}), OK, owner="mate1", builder="mate1"),
         settle("mate1"),
         pair(("mate1", "build", {"rev": CARD}),
              ("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}), OK,
              owner=None, builder=None, told=("mate1", "plan_admin_released")),
         settle("mate1"),
         # admin release with take, assign and release (the other is checked against an unassigned plan)
         pair(("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}),
              ("mate2", "take", {}), OK, owner="mate2"),
         settle(None),
         pair(("mate2", "take", {}), ("admin", "admin-release", {"reason": "e2e: pair"}), OK, owner=None,
              told=("mate2", "plan_admin_released")),
         settle("mate1"),
         pair(("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}),
              ("mate2", "assign", {"to": "mate2", "expected_owner": "mate1"}), "conflict", owner=None),
         settle("mate1"),
         pair(("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}),
              ("mate1", "release", {"expected_owner": "mate1"}), "forbidden", owner=None),
         settle("mate1"),
         pair(("mate1", "release", {"expected_owner": "mate1"}),
              ("admin", "admin-release", {"expected_owner": "mate1", "reason": "e2e: pair"}), "forbidden",
              owner=None),
         settle("mate1"),
         # a stale expected_owner: assign, then a release or an admin release naming the earlier owner, each
         # from someone whose rights pass (an editor who doesn't own it; the admin): an author who isn't the
         # owner has only the access the plan's shares give them (here comment), so they would answer 403
         pair(("mate1", "assign", {"to": "author", "expected_owner": "mate1"}),
              ("mate2", "release", {"expected_owner": "mate1"}), "conflict", owner="author"),
         pair(("author", "assign", {"to": "mate1", "expected_owner": "author"}),
              ("admin", "admin-release", {"expected_owner": "author", "reason": "e2e: stale"}), "conflict",
              owner="mate1"),
         refusals_audited("taken"),
         refusals_audited("claimed"), cost=WORKERS)
    case(37, "versions", "New app on old server: as today; old client on new server: refused where it should be",
         check("a second Library with plan ownership off (a server from before it): this brindle shares, approves "
               "and builds as today; a teammate's card offers no ownership action and each is refused ownership_off",
               _new_app_old_server),
         check("brindle from before ownership (pinned commit) on this server: its approved plan is locked "
               "until an owner's app syncs; while nobody owns it, its revision changes nothing; once a teammate owns "
               "it, it revises as any editor, and until the owner signs that revision off their assign is refused "
               "not_approved",
               _old_client_new_server), cost=CHEAP)
    case(38, "consistency", "Consistency checker reports nothing",
         no_inconsistency())
    case(39, "author-picks", "The author's approval picks reach the builder's import (F1)",
         seed(decisions=True, owner="mate1", picks={"order": "two"}),
         act("mate1", "build", rev=CARD),
         picks_arrive("mate1", {"order": "two"}), cost=WORKERS)
    case(40, "unpushed", "A released build whose worker branch was never pushed is recorded `pushed: false`, and the "
                         "next supervisor starts that worker fresh (F4)",
         # One worker at a time, released once it has committed (a worker stopped mid-edit has its edits saved
         # in a work-in-progress commit: uc12 checks that).
         seed(real=True, chain=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         still_running("author", 1),
         act("author", "release", expected_owner="author", stop_workers=True, push=False, note="e2e: not pushed"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         release_recorded(len(SPLIT), branches_at_least=1),
         check("at least one branch is recorded pushed: false",
               lambda ctx: _unpushed(ctx)),
         audited("released", 1, {"from": "author"}),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         brief_names_branches("mate1"),
         starts_fresh("mate1"), cost=WORKERS)
    case(41, "handover-busy", "Handover into a session that already holds its own open plan: the plan is not lost "
                              "and no session holds two (F6)",
         seed(approved=False),
         handover("author", into_busy=True),
         handover_launch())
    return c


def _tasks_start(ctx: Context, who: str) -> str:
    copy = ctx.copy(who)
    if copy is None:
        raise Failed(f"{who} imported nothing")

    def started():
        rows = ctx.rows(who, "SELECT t.state FROM plan_tasks pt JOIN tasks t ON t.id = pt.task_id WHERE pt.plan_id=?",
                        (copy["id"],))
        return rows if len(rows) >= len(SPLIT) and any(r["state"] != "queued" for r in rows) else None
    rows = until(f"{who}'s new supervisor to queue and start the split", started, PLAN_WAIT, LOOK)
    return f"{who}'s session runs {len(rows)} tasks ({sorted(r['state'] for r in rows)})"


def _no_builder(ctx: Context, who: str) -> str:
    """``who``'s brindle has started no supervisor for the document: no Build made one (its task names
    the document until it is briefed) and no local plan holds one."""
    from brindle.plan_ownership import BUILDER_TASK

    made = ctx.rows(who, "SELECT id FROM agents WHERE task=?", (BUILDER_TASK.format(doc_id=ctx.doc),))
    if made:
        raise Failed(f"{who}'s brindle started a builder supervisor with nobody pressing Build: {made}")
    return f"{who}: no builder supervisor started"


def _briefed(ctx: Context, who: str) -> str:
    """``who``'s builder supervisor has been sent its first message (the brief)."""
    def sent():
        copy = ctx.copy(who)
        if copy is None:
            return None
        n = ctx.rows(who, "SELECT COUNT(*) AS n FROM inbox WHERE agent_id=?", (copy["root_id"],))[0]["n"]
        return n or None
    n = until(f"{who}'s builder supervisor to get its first message", sent, QUICK, 2.0)
    return f"{who}'s builder supervisor has {n} message(s)"


def _progress(ctx: Context, landed: bool) -> str:
    """Whether any progress report of the current build has reached the Library (``build.last_heard``)."""
    def heard():
        return (_ownership(ctx).get("build") or {}).get("last_heard")
    if not landed:
        if heard() is not None:
            raise Failed(f"progress reached the Library though every progress PUT was refused: {_short(_ownership(ctx))}")
        return "no progress reached the Library"
    at = until("the build's first progress to reach the Library", heard, BUILD_WAIT, LOOK)
    return f"progress reached the Library (last heard {at})"


def _not_live(ctx: Context, who: str) -> str:
    def gone():
        copy = ctx.copy(who)
        return copy if copy is not None and copy["state"] not in ("open", "redirected", "approved") else None
    try:
        copy = until(f"{who}'s copy to be marked", gone, QUICK, 2.0)
    except Failed as e:
        raise Failed(f"{e}: it is {ctx.copy(who)}") from e
    return f"{who}'s copy is {copy['state']}"


def _teammate_shipped(ctx: Context) -> str:
    if "baseline_doc" not in ctx.state:
        raise Blocked("needs baseline-build to have run in this run")
    ctx.state["doc"] = ctx.state["baseline_doc"]
    ownership = _ownership(ctx, "mate1")
    stage = ctx.view("mate1").card(ctx.doc).stage
    merged = (ownership.get("build") or {}).get("merged")
    if stage != "shipped" or merged != len(SPLIT):
        raise Failed(f"mate1's board shows {stage!r} with {merged} merged while the author's shows shipped")
    return f"mate1's board shows shipped, {merged} merged"


def _never_shared(ctx: Context) -> str:
    a = ctx.inst("author")
    got = ctx.py("author", SEED, {"repo": str(a.checkout), "markdown": "# Kept here\n\nNever shared.",
                                  "sections": SEED_SECTIONS, "split": SEED_SPLIT, "title": "Kept here",
                                  "decisions": None})
    plan_id = got["plan"]
    rev = a.call("GET", f"/plans/{plan_id}")["rev"]
    version = a.call("POST", f"/plans/{plan_id}/versions/ask", {"rev": rev}).get("version") or 1
    a.call("POST", f"/plans/{plan_id}/versions/{version}/approve", {})
    # Approval is the version's: the plan stays open (its state) until it builds; its phase is its latest version's.
    phase = a.call("GET", f"/plans/{plan_id}").get("phase")
    shares = ctx.rows("author", "SELECT doc_id FROM plan_shares WHERE plan_id=?", (plan_id,))
    if phase not in ("approved", "building") or any(r["doc_id"] for r in shares):
        raise Failed(f"a never-shared plan is at phase {phase!r} with Library docs {shares}")
    return f"plan {plan_id} approved locally (phase {phase}) with no Library document"


def _old_app_write(ctx: Context) -> str:
    """The write an app from before ownership makes (shared_docs._write_revision): the design's next
    revision, straight to the server, from the author's account, which no longer owns the plan."""
    view = ctx.view("author").record(ctx.doc).get("design") or {}
    body = {"rev": view.get("rev"), "lede": "An old app's edit", "sections": view.get("sections") or [],
            "decisions": view.get("decisions") or [], "split": view.get("split") or []}
    status, got = ctx.run.server.api("POST", f"/analysis-docs/{quote(ctx.doc, safe='')}/design/revisions", "author",
                                     body)
    code = _code(got) or (got.get("code") if isinstance(got, dict) else None)
    if status == 200:
        raise Failed(f"the server took the old app's write from someone who no longer owns the plan: {_short(got)}")
    if status not in (403, 409):
        raise Failed(f"the old app's write failed for another reason ({status} {_short(got)})")
    return f"the old app's write was refused ({status} {code})"


def _membership(ctx: Context, who, verb: str) -> str:
    """The admin deactivates or reactivates ``who``'s membership. A deactivation is undone when the
    case ends (reactivating someone already active answers 409 conflict, which the undo accepts).
    Deactivation ends the person's sign-ins for the team (pawdelta-web orgs.deactivate_member), so
    once reactivated they sign in to brindle again, as a person must: a later case starts signed in."""
    org = ctx.run.server.seed["org_id"]

    def back(name: str) -> None:
        status, got = ctx.run.server.api("POST", f"/orgs/{org}/members/{ctx.sub(name)}/reactivate", "admin", {})
        if status != 200 and _code(got) != "conflict":
            raise Failed(f"reactivate {name}: HTTP {status} {_short(got)}")
        if status == 200:
            ctx.inst(name).sign_in_again()
    names = (who,) if isinstance(who, str) else who
    for name in names:
        status, got = ctx.run.server.api("POST", f"/orgs/{org}/members/{ctx.sub(name)}/{verb}", "admin", {})
        if status != 200:
            raise Failed(f"{verb} {name}: HTTP {status} {_short(got)}")
        if verb == "deactivate":
            ctx.undo(f"reactivate {name}", lambda name=name: back(name))
        else:
            ctx.inst(name).sign_in_again()
    return f"{verb}d {who}" + ("" if verb == "deactivate" else f"; {', '.join(names)} signed in to brindle again")


def _author_is(ctx: Context, name: str) -> str:
    author = (_ownership(ctx).get("author") or {}).get("id")
    if author != ctx.sub(name):
        raise Failed(f"the card names {ctx.name_of(author)} as author")
    return f"{name} is still the author"


def _unpushed(ctx: Context) -> str:
    if not ctx.state.get("unpushed"):
        raise Failed("no branch was recorded pushed: false")
    return f"{len(ctx.state['unpushed'])} branch(es) recorded pushed: false"


def _workers(ctx: Context, who: str, plan_id: str) -> dict[str, dict]:
    """Each split worker's task on ``who``'s copy ``plan_id``: {worker: {task, state, branch}}."""
    rows = ctx.rows(who, "SELECT pt.worker_id, t.id, t.state, t.branch FROM plan_tasks pt JOIN tasks t "
                         "ON t.id = pt.task_id WHERE pt.plan_id=?", (plan_id,))
    return {r["worker_id"]: {"task": r["id"], "state": r["state"], "branch": r["branch"]} for r in rows}


def merged_first(who: str, at_least: int = 1) -> Step:
    """Wait until ``at_least`` of the build's workers have merged on ``who``'s machine."""
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} has no copy of the plan")

        def merged():
            got = [w for w, t in _workers(ctx, who, copy["id"]).items() if t["state"] == "merged"]
            return got if len(got) >= at_least else None
        got = until(f"{at_least} of the build's workers to merge on {who}'s machine", merged, BUILD_WAIT, LOOK)
        ctx.state["merged_workers"] = got
        return f"merged on {who}'s machine before the release: {got}"
    return Step(f"{at_least} worker{'' if at_least == 1 else 's'} of the build merge{'s' if at_least == 1 else ''} on "
                f"{who}'s machine before anything else", do)


def _ahead(ctx: Context, who: str, root_id: str, branch: str) -> int:
    """How many commits ``branch`` holds beyond the session branch of ``root_id``, in ``who``'s
    repository (worker worktrees share its refs); 0 when either is missing."""
    import subprocess

    base = ctx.rows(who, "SELECT w.branch FROM agents a JOIN workspaces w ON w.id = a.workspace_id WHERE a.id=?",
                    (root_id,))
    if not base or not base[0]["branch"]:
        return 0
    got = subprocess.run(["git", "-C", str(ctx.inst(who).checkout), "rev-list", "--count", branch, "--not",
                          base[0]["branch"]], capture_output=True, text=True)
    return int(got.stdout.strip()) if got.returncode == 0 and got.stdout.strip().isdigit() else 0


def still_running(who: str, at_least: int = 1) -> Step:
    """Wait until ``at_least`` of the build's workers that have not merged have committed on their branch
    on ``who``'s machine: work a release must record as a branch (a worker stopped before its first
    commit leaves nothing to carry on from, and its branch goes with its workspace)."""
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} has no copy of the plan")

        def committed():
            got = {w: t["branch"] for w, t in _workers(ctx, who, copy["id"]).items()
                   if t["state"] != "merged" and t["branch"] and _ahead(ctx, who, copy["root_id"], t["branch"])}
            return got if len(got) >= at_least else None
        got = until(f"{at_least} unmerged worker(s) to commit on {who}'s machine", committed, BUILD_WAIT, LOOK)
        ctx.state["with_work"] = sorted(got)
        return f"committed, not merged, on {who}'s machine: {got}"
    return Step(f"{at_least} worker{'' if at_least == 1 else 's'} of the build committed on its branch, not merged, "
                f"on {who}'s machine", do)


WIP_FILE, WIP_TEXT = "notes/e2e-wip.txt", "e2e: an edit not yet committed\n"


def mid_edit(who: str) -> Step:
    """A worker of the build on ``who``'s machine, still at work and not merged, has an edit it hasn't
    committed: the harness writes ``WIP_FILE`` into its worktree, as a worker stopped mid-edit leaves it."""
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} has no copy of the plan")
        for worker, t in sorted(_workers(ctx, who, copy["id"]).items()):
            if t["state"] != "started":
                continue
            rows = ctx.rows(who, "SELECT w.path, w.branch FROM tasks t JOIN agents a ON a.id = t.agent_id "
                                 "JOIN workspaces w ON w.id = a.workspace_id WHERE t.id=?", (t["task"],))
            if rows and rows[0]["path"] and pathlib.Path(rows[0]["path"]).is_dir():
                path = pathlib.Path(rows[0]["path"]) / WIP_FILE
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(WIP_TEXT)
                ctx.state["wip"] = {"worker": worker, "branch": rows[0]["branch"]}
                return f"worker {worker} has an uncommitted {WIP_FILE} in its worktree on {rows[0]['branch']}"
        raise Failed(f"no worker of the build is at work in a worktree on {who}'s machine")
    return Step(f"a worker still at work on {who}'s machine has an uncommitted edit ({WIP_FILE})", do)


def edit_kept(who: str) -> Step:
    """The release stopped the worker ``mid_edit`` wrote into without losing its edit: the worker's
    branch holds ``WIP_FILE`` as it was written, the commit that put it there is brindle's
    work-in-progress commit (its subject starts ``plan_ownership.WIP_SUBJECT`` and its message
    carries the ``WIP_TRAILER`` line), not one the live worker made itself, and the release recorded
    that branch."""
    def do(ctx: Context) -> str:
        import subprocess

        from brindle import plan_ownership

        wip = ctx.state.get("wip")
        if not wip:
            raise Failed("no worker was left mid-edit")
        named = [b for b in ctx.state.get("branches") or [] if b["worker"] == wip["worker"]]
        if not named or named[0]["name"] != wip["branch"]:
            raise Failed(f"the release did not record worker {wip['worker']}'s branch {wip['branch']}: "
                         f"{ctx.state.get('branches')}")
        got = subprocess.run(["git", "-C", str(ctx.inst(who).checkout), "show", f"{wip['branch']}:{WIP_FILE}"],
                             capture_output=True, text=True)
        if got.returncode != 0 or got.stdout != WIP_TEXT:
            raise Failed(f"branch {wip['branch']} does not hold the uncommitted edit {WIP_FILE}: "
                         f"{(got.stderr or got.stdout).strip()}")
        by = subprocess.run(["git", "-C", str(ctx.inst(who).checkout), "log", "-1", "--format=%B", wip["branch"],
                             "--", WIP_FILE], capture_output=True, text=True)
        message = by.stdout.strip()
        if (by.returncode != 0 or not message.startswith(plan_ownership.WIP_SUBJECT)
                or plan_ownership.WIP_TRAILER not in message.splitlines()):
            raise Failed(f"{WIP_FILE} on branch {wip['branch']} was not put there by brindle's work-in-progress "
                         f"commit: {message[:200] or by.stderr.strip()}")
        return f"branch {wip['branch']} holds {WIP_FILE} in brindle's work-in-progress commit, and the release recorded it"
    return Step(f"the stopped worker's branch holds its uncommitted edit ({WIP_FILE}) in brindle's work-in-progress "
                "commit, and the release recorded that branch", do)


def done_on_copy(who: str) -> Step:
    """On ``who``'s copy, every worker the release recorded done is merged on their board and is never
    assigned again, once their supervisor has assigned every other worker."""
    def do(ctx: Context) -> str:
        done = ctx.state.get("done") or []
        if not done:
            raise Failed("the release recorded no merged worker to look for")
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} imported nothing")
        rest = [w["id"] for w in SEED_SPLIT if w["id"] not in done]
        until(f"{who}'s supervisor to assign the workers left ({rest})",
              lambda: set(rest) <= set(_workers(ctx, who, copy["id"])) or None, PLAN_WAIT, LOOK)
        again = [w for w in done if w in _workers(ctx, who, copy["id"])]
        if again:
            raise Failed(f"{who}'s supervisor assigned {again} again, though the previous builder merged them")
        board = {t.get("id"): t.get("state") for t in ctx.view(who).card(ctx.doc).tasks}
        not_done = {w: board.get(w) for w in done if board.get(w) != "merged"}
        if not_done:
            raise Failed(f"{who}'s board shows the workers the previous builder merged as {not_done}, not merged")
        return f"{who}'s board shows {done} merged and its supervisor assigned only {rest}"
    return Step(f"on {who}'s copy the merged workers show merged and are not assigned again", do)


def starts_fresh(who: str) -> Step:
    """Each worker whose branch was never pushed is started again on ``who``'s machine from scratch: the
    branch is on no remote, its commits are not in ``who``'s repository, and ``who``'s supervisor
    assigns that worker a task of its own."""
    def do(ctx: Context) -> str:
        import subprocess

        unpushed = ctx.state.get("unpushed") or []
        if not unpushed:
            raise Failed("no branch was recorded pushed: false")
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} imported nothing")
        theirs, author = ctx.inst(who).checkout, ctx.inst("author").checkout
        seen = []
        for b in unpushed:
            remote = subprocess.run(["git", "-C", str(theirs), "ls-remote", "--heads", "origin", b["name"]],
                                    capture_output=True, text=True)
            if remote.returncode != 0 or remote.stdout.strip():
                raise Failed(f"branch {b['name']} is on the remote ({remote.stdout.strip() or remote.stderr.strip()}), "
                             "though recorded never pushed")
            head = subprocess.run(["git", "-C", str(author), "rev-parse", "--verify", "--quiet",
                                   f"{b['name']}^{{commit}}"], capture_output=True, text=True).stdout.strip()
            if head and subprocess.run(["git", "-C", str(theirs), "cat-file", "-e", f"{head}^{{commit}}"],
                                       capture_output=True).returncode == 0:
                raise Failed(f"{who}'s repository has the unpushed branch's commit {head[:10]}")
            task = until(f"{who}'s supervisor to assign worker {b['worker']} afresh",
                         lambda b=b: _workers(ctx, who, copy["id"]).get(b["worker"]), PLAN_WAIT, LOOK)
            if task["branch"] == b["name"]:
                raise Failed(f"{who}'s task for {b['worker']} is on the old branch {b['name']}")
            seen.append(f"{b['worker']}: new task {task['task']} on {task['branch'] or 'its own branch'}"
                        + (f", old head {head[:10]} absent" if head else ""))
        return f"{who} starts afresh: " + "; ".join(seen)
    return Step(f"{who} starts each never-pushed worker afresh: its branch is on no remote, its commits are not in "
                f"{who}'s repository, and {who}'s supervisor assigns that worker a new task", do)


# -- mixed versions (uc37) -------------------------------------------------------------------------


def _seed_elsewhere(ctx: Context, inst, server, approve: bool = True, reader_sign_off: bool = False
                    ) -> tuple[str, str, int]:
    """The author's plan on another installation (an older brindle, or a brindle on another Library):
    proposed by a supervisor that runs no process, shared to that Library's org with edit access, asked,
    and approved. ``reader_sign_off``: the author first signs the Library's revision off in the reader,
    as on a brindle from before ownership, whose sync never sends the owner's sign-off. Answers (plan
    id, doc id, version)."""
    got = ctx.py(inst, SEED, {"repo": str(inst.checkout), "markdown": f"# {PLAN_TITLE}\n\nTwo one-line edits.",
                              "sections": SEED_SECTIONS, "split": SEED_SPLIT, "title": PLAN_TITLE, "decisions": None})
    plan_id = got["plan"]
    inst.call("POST", f"/plans/{plan_id}/share", {"scope": {"kind": "org", "id": server.seed["org_id"]},
                                                  "access": "edit"})
    doc = ctx.rows(inst, "SELECT doc_id FROM plan_shares WHERE plan_id=?", (plan_id,))
    if not doc or not doc[0]["doc_id"]:
        raise Failed(f"sharing on {inst.root.name} left no Library doc")
    rev = inst.call("GET", f"/plans/{plan_id}")["rev"]
    version = inst.call("POST", f"/plans/{plan_id}/versions/ask", {"rev": rev}).get("version") or 1
    inst.call("POST", f"/plans/{plan_id}/sync", {})
    if reader_sign_off:
        remote = ctx.rows(inst, "SELECT remote_rev FROM plan_shares WHERE plan_id=?", (plan_id,))[0]["remote_rev"]
        inst.call("POST", f"/shared-designs/{quote(doc[0]['doc_id'], safe='')}/sign-offs",
                  {"repo": str(inst.checkout), "rev": remote})
    if approve:
        inst.call("POST", f"/plans/{plan_id}/versions/{version}/approve", {})
        inst.call("POST", f"/plans/{plan_id}/sync", {})
    return plan_id, doc[0]["doc_id"], version


def _new_app_old_server(ctx: Context) -> str:
    """This brindle on a Library from before plan ownership (its setting off): the author shares,
    approves and builds as today; a teammate's card offers no ownership action, and each is refused
    ``ownership_off``."""
    from driver import View

    lib = ctx.run.library("old-server", "off")
    a, m = ctx.run.install("a-old", "author", lib), ctx.run.install("m-old", "mate1", lib)
    plan_id, doc, version = _seed_elsewhere(ctx, a, lib)
    path = f"/library/designs/{quote(doc, safe='')}/ownership/"
    can = ((View(m, lib).record(doc).get("design") or {}).get("ownership") or {}).get("can") or {}
    if any(can.values()):
        raise Failed(f"on a server with ownership off, mate1's card offers {sorted(k for k, v in can.items() if v)}")
    seen = ["mate1's card offers no ownership action"]
    for action, body in (("take", {}), ("assign", {"to": lib.account("mate1")["sub"]}), ("build", {"rev": None})):
        if action == "build":
            body = {"rev": (View(m, lib).record(doc).get("design") or {}).get("rev")}
        status, got = m.try_call("POST", path + action, body)
        if status == 200 or _code(got) != "ownership_off":
            raise Failed(f"mate1's {action} on a server with ownership off: HTTP {status} {_short(got)}, "
                         "not refused ownership_off")
        seen.append(f"mate1's {action} refused ownership_off")
    status, got = a.try_call("POST", f"/plans/{plan_id}/versions/{version}/build", {})
    if status != 200:
        raise Failed(f"the author's own Build on a server with ownership off: HTTP {status} {_short(got)}")
    state = a.call("GET", f"/plans/{plan_id}").get("state")
    if state not in ("approved", "building"):
        raise Failed(f"the author's plan is {state!r} after its Build")
    seen.append(f"the author shared, approved and built it as today (plan {state})")
    return "new app, old server: " + "; ".join(seen)


DESIGN_WRITE = ("POST", "PUT", "PATCH", "DELETE")

# The brindle uc37 runs as "a client from before plan ownership": the merge-base of brindle/session-6 (the
# plan-ownership work) with origin/main, taken on 2026-12-08 (origin/main's tip then, 2026-12-07). Pinned, so
# the case keeps testing the same old client after the feature reaches main.
PRE_OWNERSHIP = "2fe9acf9e7ca1bbbd061e1394fb840dc56399299"


def _old_client_new_server(ctx: Context) -> str:
    """brindle from before plan ownership (``PRE_OWNERSHIP``) as a second machine of the author's, on this
    server, refused where the server's rules say (plan-ownership/server.md 0 #3, #14 and 3.3): its
    approved plan is locked until an owner's app syncs (a teammate's take refused
    ``awaiting_owner_sync``); once the admin releases it, nobody owns it and the old client's revision
    is refused, the head staying; once a teammate takes it, the old client revises as any editor may
    (as before the feature), and the new revision is not approved until its owner signs it off, so the
    owner's assign of it is refused ``not_approved``."""
    old = ctx.run.install("a-main", "author", ctx.run.server, source=ctx.run.brindle_at(PRE_OWNERSHIP))
    plan_id, doc, version = _seed_elsewhere(ctx, old, ctx.run.server, reader_sign_off=True)
    ctx.state["doc"], ctx.state["t0"] = doc, time.time()
    seen = []
    status, got = _press(ctx, "mate1", "take", {})
    seen.append(_judge(ctx, "mate1", "take", status, got, "awaiting_owner_sync", holder="author"))
    status, got = _press(ctx, "admin", "admin-release", {"reason": "e2e: the author's old app never syncs",
                                                          "expected_owner": "author"})
    seen.append(_judge(ctx, "admin", "admin-release", status, got, OK))

    def head() -> int | None:
        return (ctx.view("mate1").record(doc).get("design") or {}).get("rev")

    def old_writes(press: str) -> list:
        """What the old client sends to the design when it opens a draft (or syncs one already open)."""
        old.wire.seen.clear()
        status, got = old.try_call("POST", f"/plans/{plan_id}/draft", {}) if press == "draft" else (None, None)
        old.try_call("POST", f"/plans/{plan_id}/sync", {})
        writes = [(m, p.split("?")[0].rsplit("/design", 1)[-1] or "/design", s) for m, p, s in old.wire.seen
                  if m in DESIGN_WRITE and "/design" in p and quote(doc, safe="") in p]
        if not writes:
            raise Failed(f"the old client sent no write to the design ({press}: HTTP {status} {_short(got)}; it "
                         f"sent {[(m, p, s) for m, p, s in old.wire.seen][:20]})")
        return writes

    before = head()
    writes = old_writes("draft")
    landed = [w for w in writes if w[2] is not None and 200 <= w[2] < 300 and w[1] != "/draft"]
    if landed or head() != before:
        raise Failed(f"with nobody owning the plan, the server took the old client's revision {landed} "
                     f"(head {before} -> {head()})")
    seen.append(f"unassigned: the old client's write(s) {writes} change nothing; the head stays at {before}")
    status, got = _press(ctx, "mate1", "take", {})
    seen.append(_judge(ctx, "mate1", "take", status, got, OK))
    writes = old_writes("draft")         # a draft still open from before only syncs: its press is not judged
    if head() == before:
        raise Failed(f"owned by mate1, the old client's revision (an editor's, as before the feature) did not land: "
                     f"{writes}")
    seen.append(f"owned by mate1: the old client revises as an editor ({writes}); head {before} -> {head()}")
    # Not judged by Build: a plan an old client shared carries no repo_key until its owner's upgraded app
    # syncs (server finding F2), so the teammate's brindle stops at its local not_cloned before asking.
    status, got = _press(ctx, "mate1", "assign", {"to": "mate2", "expected_owner": "mate1"})
    seen.append(_judge(ctx, "mate1", "assign", status, got, "not_approved"))
    return f"old client ({PRE_OWNERSHIP[:8]}), new server: " + "; ".join(seen)


CASES = [
    Case("plus-address", "Account creation accepts a '+' address", plus_address),
    Case("side-by-side", "N brindle installations side by side share no state", side_by_side),
    Case("baseline-build", "Propose, share, sign off, build, merge: author's board to Shipped", baseline_build,
         cost=WORKERS),
]
CASES += ownership_cases()


def mail_lines(mail: list[dict], people: dict) -> list[str]:
    """What the server tried to send (its mail log) and where it went; for mail sent through Workspace SMTP
    (--real-smtp), the Gmail search that finds it."""
    out = []
    names = {p["email"]: n for n, p in people.items()}
    for m in mail:
        for to in m.get("to") or []:
            line = f"to {names.get(to, '?')} <{to}>: \"{m.get('subject')}\""
            if not m.get("sent"):
                out.append(line + (" (send failed)" if m.get("smtp_configured") else
                                   " (not sent: no mail server configured)"))
            elif m.get("smtp") == "mailpit":
                out.append(line + " (delivered to the run's Mailpit)")
            else:
                when = time.strftime("%Y/%m/%d", time.localtime(m.get("at", 0)))
                out.append(line + f" (sent through Workspace SMTP); confirm with Gmail search "
                                  f"`to:{to} subject:\"{m.get('subject')}\" after:{when}`")
    return out
