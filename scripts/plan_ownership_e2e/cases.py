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
import threading
import time
from dataclasses import dataclass, field
from typing import Callable
from urllib.parse import quote

from common import Blocked, Failed, pause, until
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
        """The case's own function, or its steps in order (each one's observation, joined)."""
        if self.run is not None:
            return self.run(ctx)
        ctx.begin()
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
        self.state: dict = {}

    def begin(self) -> None:
        """A stepped case starts with no plan of its own; mail and audit are counted from here."""
        for k in ("doc", "plan", "version", "root", "behind", "losers", "winner", "loser"):
            self.state.pop(k, None)
        self.state["t0"] = time.time()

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

    def py(self, name: str, code: str, payload: dict) -> dict:
        """Run ``code`` with ``name``'s installation's brindle and home, for what no daemon route does
        (a supervisor's own call, say); it reads JSON on stdin and prints one JSON line."""
        import subprocess

        inst = self.inst(name)
        got = subprocess.run([inst.python, "-c", code], input=json.dumps(payload), env=inst.env(),
                             cwd=str(inst.home), capture_output=True, text=True)
        if got.returncode != 0:
            raise Failed(f"{name}'s brindle: {got.stderr.strip()[-800:]}")
        return json.loads(got.stdout.strip().splitlines()[-1])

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


# -- the plan-ownership use cases (docs/design/plan-ownership-spec.md section 6) -------------------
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
NONE = "none"                    # local=NONE: no local copy of the plan at all
CARD = "card"                    # rev=CARD: the revision on the presser's own card
WINNER, LOSER = "winner", "loser"   # the two sides of the last race
ASSIGNED_MAIL = "A plan was assigned to you on brindle"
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
    "dest = db.get_workspace(a['dest']) if a.get('dest') else workspaces.create(db, a['repo'], a['branch'])\n"
    "new = sessions.handover_to(db, a['root'], dest, 'e2e handover', provider='subagent').agent\n"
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


def _mail_to(ctx: Context, name: str, subject: str) -> list[dict]:
    email = next(p.email for p in ctx.run.people if p.name == name)
    return [m for m in ctx.run.server.mail()
            if m.get("at", 0) >= ctx.state["t0"] and email in (m.get("to") or []) and subject in (m.get("subject") or "")]


def mailed(to: str, subject: str = ASSIGNED_MAIL, count: int = 1) -> Step:
    """The server recorded ``count`` email(s) to ``to`` with ``subject`` since the plan was seeded."""
    def do(ctx: Context) -> str:
        name = _who(ctx, to)
        if count:
            until(f"the email to {name}", lambda: len(_mail_to(ctx, name, subject)) >= count, QUICK, 2.0)
        got = len(_mail_to(ctx, name, subject))
        if got != count:
            raise Failed(f"{got} emails \"{subject}\" to {name}, not {count}")
        return f"{count} email(s) to {name}"
    return Step(f"the server recorded {count} email \"{subject}\" to {to}", do)


def no_mail() -> Step:
    def do(ctx: Context) -> str:
        sent = [m for m in ctx.run.server.mail() if m.get("at", 0) >= ctx.state["t0"]
                and "plan" in (m.get("subject") or "").lower()]
        if sent:
            raise Failed(f"the server sent {[(m['to'], m['subject']) for m in sent]}")
        return "no email"
    return Step("the server recorded no email about the plan", do)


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
        }[verb]
        status, got = ctx.inst(name).try_call(method, path, body)
        return _judge(ctx, name, f"{verb}s their copy", status, got, expect)
    then = "" if expect == OK else f": refused {expect}"
    return Step(f"{who} {verb}s their own copy of the plan in their app{then}", do)


def stop(who: str) -> Step:
    def do(ctx: Context) -> str:
        ctx.inst(who).stop()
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
        (inst.checkout.rename(aside) if away else aside.rename(inst.checkout))
        return f"{who}'s checkout {'moved aside' if away else 'back'}"
    return Step(f"{who}'s checkout of the repository is {'moved aside' if away else 'put back'}", do)


def cannot(reason: str) -> Step:
    """A step the harness has no deterministic way to drive: the case reports Blocked with ``reason``."""
    def do(ctx: Context) -> str:
        raise Blocked(reason)
    return Step(f"(not driven by the harness: {reason})", do)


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


def _real_plan(ctx: Context) -> str:
    """The author's real supervisor proposes the two-task plan and queues its split (baseline-build's steps 1-2)."""
    a = ctx.inst("author")
    started = a.call("POST", "/sessions", {"repo": str(a.checkout), "prompt": _prompt(), "name": "e2e plan",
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
         owner_syncs: bool = True, picks: dict | None = None) -> Step:
    """The author's plan, shared (org: comment; mate1, mate2: edit) and, with ``approved``, approved by
    the author. ``owner``: who holds it once seeded (the author, as approved; None: the author released
    it, so nobody; a name: the author assigned it to them). ``real``: proposed by a real supervisor that
    queues the split's two tasks (else by a supervisor that runs no process). ``owner_syncs``: the
    author's app syncs once approved (False: it goes offline first, as an app from before ownership)."""
    bits = ["a real supervisor proposes the two-task plan and queues its tasks" if real else
            "the author's session proposes the two-task plan"]
    if decisions:
        bits.append("with one decision")
    bits.append("the author shares it (org: comment; mate1, mate2: edit) and asks for approval")
    if approved:
        bits.append("approves it" + (f" picking {picks}" if picks else "")
                    + (" and their app syncs" if owner_syncs else "; their app goes offline before it syncs"))
    if approved and owner is None:
        bits.append("then releases it (nobody owns it)")
    elif approved and owner not in (None, "author"):
        bits.append(f"then assigns it to {owner}")

    def do(ctx: Context) -> str:
        a = ctx.inst("author")
        if real:
            plan_id = _real_plan(ctx)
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
            a.call("POST", f"/plans/{plan_id}/versions/{version}/approve", {"picks": picks} if picks else {})
            if not owner_syncs:
                a.stop()
            else:
                a.call("POST", f"/plans/{plan_id}/sync", {})   # the owner's sign-off, and ownership's first sync
                if owner is None:
                    status, got = _press(ctx, "author", "release", {"note": "e2e: unassigned"})
                    _judge(ctx, "author", "release", status, got, OK)
                elif owner != "author":
                    status, got = _press(ctx, "author", "assign", {"to": owner, "expected_owner": "author"})
                    _judge(ctx, "author", "assign", status, got, OK)
        ctx.state["t0"] = time.time()        # mail and audit counted from here
        return f"plan {plan_id} seeded as doc {ctx.doc}"
    return Step("seed: " + "; ".join(bits), do)


# -- checks only some cases need ------------------------------------------------------------------


def _ownership(ctx: Context, name: str = "admin") -> dict:
    return (ctx.view(name).record(ctx.doc).get("design") or {}).get("ownership") or {}


def release_recorded(total: int) -> Step:
    """The release recorded every worker: merged ones in ``done``, the rest as branches."""
    def do(ctx: Context) -> str:
        last = _ownership(ctx).get("last_release") or {}
        done, branches = last.get("done") or [], last.get("branches") or []
        if len(done) + len(branches) != total:
            raise Failed(f"the release recorded {len(done)} done and {len(branches)} branches, not {total} workers")
        ctx.state["branches"] = [b.get("branch") for b in branches]
        unpushed = [b.get("branch") for b in branches if b.get("pushed") is False]
        ctx.state["unpushed"] = unpushed
        return f"release recorded {len(done)} done, {len(branches)} branches ({len(unpushed)} not pushed)"
    return Step(f"the card's last release records all {total} workers: merged ones done, the rest with their "
                "branch and whether it was pushed", do)


def brief_names_branches(who: str) -> Step:
    """The new supervisor ``who``'s Build started is told of each recorded branch."""
    def do(ctx: Context) -> str:
        copy = ctx.copy(who)
        if copy is None:
            raise Failed(f"{who} imported nothing")
        task = (ctx.rows(who, "SELECT task FROM agents WHERE id=?", (copy["root_id"],)) or [{}])[0].get("task") or ""
        missing = [b for b in ctx.state.get("branches", []) if b and b not in task]
        if missing:
            raise Failed(f"{who}'s new supervisor's brief doesn't name {missing}")
        return f"{who}'s new supervisor is told of {len(ctx.state.get('branches', []))} branch(es)"
    return Step(f"{who}'s new supervisor's brief names every recorded branch", do)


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
        got = ctx.py(who, code, {"plan": copy["id"], "markdown": f"# {PLAN_TITLE}\n\nRevised.",
                                 "sections": SEED_SECTIONS, "split": SEED_SPLIT})
        if bool(got.get("ok")) != expect_ok:
            raise Failed(f"{who} {label}: expected {'success' if expect_ok else 'a refusal'}, got {got}")
        return f"{who} {label}: {'ok' if expect_ok else 'refused ' + str(got.get('code'))}"
    return Step(f"{who}'s brindle {label}: {'accepted' if expect_ok else 'refused'}", do)


def revision_reaches_library(rev_from: int) -> Step:
    def do(ctx: Context) -> str:
        rev = until("the Library's head to move on", lambda: ((ctx.view("author").record(ctx.doc).get("design") or {})
                                                                 .get("rev") or 0) > rev_from or None, QUICK, 2.0)
        return f"the same document's head moved on ({rev})"
    return Step("the revision lands on the same Library document (its head moves on) and its review restarts", do)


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


def no_inconsistency() -> Step:
    def do(ctx: Context) -> str:
        raise Blocked("no consistency checker for plan ownership exists to run (spec section 6, w12): "
                      "scripts/plan_ownership_e2e has none and pawdelta-web ships none")
    return Step("the consistency checker over every plan this run made reports nothing", do)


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
         act("author", "assign", to="mate2", expected_owner="mate1"),
         sees(EVERYONE, owner="mate2", assigned_by="author"),
         sees("mate1", inbox="plan_moved"),
         sees("mate2", inbox="plan_assigned"),
         mailed("mate2"),
         audited("assigned", 1, {"to": "mate2", "from": "mate1"}))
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
         act("author", "release", "task_running", expected_owner="author"),
         act("author", "release", expected_owner="author", stop_workers=True, push=True, note="e2e: handing on"),
         sees(EVERYONE, column="approved", owner=None, builder=None),
         release_recorded(len(SPLIT)),
         audited("released", 1), cost=WORKERS)
    case(13, "next-builder", "Next builder: merged workers arrive done; branches reach supervisor",
         seed(real=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         act("author", "release", expected_owner="author", stop_workers=True, push=True, note="e2e: handing on"),
         release_recorded(len(SPLIT)),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", owner="mate1", builder="mate1"),
         sees("mate1", local="approved"),
         brief_names_branches("mate1"), cost=WORKERS)
    case(14, "admin-release", "Admin release with reason: owner told, audited; non-admin refused",
         seed(owner="mate1"),
         act("mate2", "admin-release", "forbidden", reason="e2e: not an admin"),
         act("admin", "admin-release", expected_owner="mate1", reason="e2e: mate1 left the team"),
         sees(EVERYONE, column="approved", owner=None),
         sees("mate1", inbox="plan_admin_released"),
         sees("author", inbox="plan_admin_released"),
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
    case(21, "import-fails", "Import fails after claim: \"claimed, not started\"; Build again and release both work",
         seed(owner=None),
         cannot("needs a fault between the Library's claim and the local import, which no route or setting "
                "injects; tests/test_plan_take.py::test_a_build_stopped_after_its_claim_is_resumed_by_the_next_sync "
                "drives it in-process"),
         act("mate1", "build", rev=CARD),
         act("mate1", "release", expected_owner="mate1"),
         sees(EVERYONE, owner=None, builder=None))
    case(22, "assign-running", "Owner of a running build assigns it on: card back to Approved; assignee builds",
         seed(real=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         act("author", "assign", to="mate1", expected_owner="author", stop_workers=True, push=True),
         sees(EVERYONE, column="approved", owner="mate1", builder=None),
         sees("mate1", inbox="plan_assigned"),
         mailed("mate1"),
         act("mate1", "build", rev=CARD),
         sees(EVERYONE, column="building", builder="mate1"), cost=WORKERS)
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
         supervisor_call("mate1", REVISE, "publishes a revision from mate1's builder session", expect_ok=True),
         revision_reaches_library(1),
         sees(EVERYONE, column="in-review", owner="mate1"), cost=WORKERS)
    case(26, "never-shared", "A never-shared plan behaves as before",
         check("the author's session proposes a plan, asks for and gives approval, never sharing it: no Library "
               "document, no ownership, approved locally", _never_shared))
    case(27, "authors-copy", "Author's copy after a change of owner: readable, not approvable or buildable",
         seed(owner="mate1"),
         local("author", "sync"),
         sees("author", local="taken", owner="mate1"),
         local("author", "read"),
         local("author", "approve", "taken"),
         local("author", "build", "taken"))
    case(28, "author-offline", "Author offline while the plan changes hands: cannot build; `taken` at sync",
         seed(owner=None),
         stop("author"),
         act("mate1", "take"),
         start("author"),
         local("author", "build", "taken"),
         local("author", "sync"),
         sees("author", local="taken", owner="mate1", inbox="plan_taken"))
    case(29, "handover", "Handover carries its plan: new supervisor can revise it",
         seed(approved=False),
         handover("author", into_busy=False),
         supervisor_call("author", REVISE, "publishes a revision from the new supervisor", expect_ok=True),
         revision_reaches_library(1))
    case(30, "pre-release-lock", "Pre-release approved plan locked until owner's app syncs; admin release unlocks",
         seed(owner_syncs=False),
         act("mate1", "take", "awaiting_owner_sync"),
         act("admin", "admin-release", reason="e2e: the author's app is gone"),
         sees(EVERYONE, owner=None),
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
         act("mate2", "release", note="e2e: mate1 left"),
         sees(EVERYONE, owner=None),
         act("mate2", "build", rev=CARD),
         check("the admin deactivates mate2's membership while mate2 builds",
               lambda ctx: _membership(ctx, "mate2", "deactivate")),
         act("admin", "admin-release", reason="e2e: mate2 left"),
         sees(("author", "admin", "commenter"), owner=None, builder=None),
         check("the card still names the author as its author",
               lambda ctx: _author_is(ctx, "author")),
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
         audited("released", 1),
         audited("ownership_refused", 1, {"code": "taken"}))
    case(34, "twice", "Each action sent twice: one audit entry, notice, email",
         seed(owner=None),
         act("mate1", "take"),
         act("mate1", "take"),
         act("mate1", "assign", to="mate2", expected_owner="mate1"),
         act("mate1", "assign", to="mate2", expected_owner="mate1"),
         sees("mate2", inbox="plan_assigned"),
         mailed("mate2", count=1),
         audited("taken", 1),
         audited("assigned", 1))
    case(35, "stopped", "brindle stopped after each Build step and after a release: recovers per 5.3",
         seed(owner="mate1"),
         act("mate1", "release", expected_owner="mate1"),
         stop("mate1"),
         start("mate1"),
         sees("mate1", owner=None, local=NONE),
         cannot("stopping brindle between a Build's own steps (claim, import, session start, brief) needs a "
                "fault at each step; tests/test_plan_take.py and tests/test_plan_taken.py stop it at each one "
                "in-process"))
    case(36, "race-pairs", "Each race pair on the real database, both orders",
         seed(owner=None),
         race(("mate1", "take", {}), ("mate2", "take", {}), "taken"),
         act(WINNER, "release", expected_owner=WINNER),
         race(("mate2", "take", {}), ("mate1", "take", {}), "taken"),
         act(WINNER, "release", expected_owner=WINNER),
         race(("mate1", "build", {"rev": CARD}), ("mate2", "build", {"rev": CARD}), "claimed"),
         refusals_audited("taken"),
         refusals_audited("claimed"), cost=WORKERS)
    case(37, "versions", "New app on old server: as today; old client on new server: refused where it should be",
         seed(owner="mate1"),
         check("an old client (no ownership route) writes the plan on the new server: refused",
               _old_app_write),
         cannot("a new app on an old server needs a second Library started without BRINDLE_PLAN_OWNERSHIP; the "
                "harness starts one Library per run"))
    case(38, "consistency", "Consistency checker reports nothing",
         no_inconsistency())
    case(39, "author-picks", "The author's approval picks reach the builder's import (F1)",
         seed(decisions=True, owner="mate1", picks={"order": "two"}),
         act("mate1", "build", rev=CARD),
         picks_arrive("mate1", {"order": "two"}), cost=WORKERS)
    case(40, "unpushed", "A released build whose worker branch was never pushed is recorded `pushed: false`, and the "
                         "next supervisor starts that worker fresh (F4)",
         seed(real=True),
         local("author", "build"),
         sees("author", column="building", within=BUILD_WAIT),
         act("author", "release", expected_owner="author", stop_workers=True, push=False, note="e2e: not pushed"),
         release_recorded(len(SPLIT)),
         check("at least one branch is recorded pushed: false",
               lambda ctx: _unpushed(ctx)),
         act("mate1", "build", rev=CARD),
         brief_names_branches("mate1"), cost=WORKERS)
    case(41, "handover-busy", "Handover into a session that already holds its own open plan: the plan is not lost "
                              "and no session holds two (F6)",
         seed(approved=False),
         handover("author", into_busy=True))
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


def _teammate_shipped(ctx: Context) -> str:
    if "doc" not in ctx.state:
        raise Blocked("needs baseline-build to have run in this run")
    ownership = _ownership(ctx, "mate1")
    stage = ctx.view("mate1").card(ctx.state["doc"]).stage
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
    state = a.call("GET", f"/plans/{plan_id}").get("state")
    shares = ctx.rows("author", "SELECT doc_id FROM plan_shares WHERE plan_id=?", (plan_id,))
    if state not in ("approved", "building") or any(r["doc_id"] for r in shares):
        raise Failed(f"a never-shared plan is {state!r} with Library docs {shares}")
    return f"plan {plan_id} approved locally with no Library document"


def _old_app_write(ctx: Context) -> str:
    """The write an app from before ownership makes (shared_docs._write_revision): the design's next
    revision, straight to the server, from the author's account, which no longer owns the plan."""
    view = ctx.view("author").record(ctx.doc).get("design") or {}
    body = {"rev": view.get("rev"), "lede": "An old app's edit", "sections": view.get("sections") or [],
            "decisions": view.get("decisions") or [], "split": view.get("split") or []}
    status, got = ctx.run.server.api("POST", f"/analysis-docs/{quote(ctx.doc, safe='')}/design/revisions", "author",
                                     body)
    code = _error(got).get("code") or (got.get("code") if isinstance(got, dict) else None)
    if status == 200:
        raise Failed(f"the server took the old app's write from someone who no longer owns the plan: {_short(got)}")
    if status not in (403, 409):
        raise Failed(f"the old app's write failed for another reason ({status} {_short(got)})")
    return f"the old app's write was refused ({status} {code})"


def _membership(ctx: Context, who, verb: str) -> str:
    org = ctx.run.server.seed["org_id"]
    for name in ((who,) if isinstance(who, str) else who):
        status, got = ctx.run.server.api("POST", f"/orgs/{org}/members/{ctx.sub(name)}/{verb}", "admin", {})
        if status != 200:
            raise Failed(f"{verb} {name}: HTTP {status} {_short(got)}")
    return f"{verb}d {who}"


def _author_is(ctx: Context, name: str) -> str:
    author = (_ownership(ctx).get("author") or {}).get("id")
    if author != ctx.sub(name):
        raise Failed(f"the card names {ctx.name_of(author)} as author")
    return f"{name} is still the author"


def _unpushed(ctx: Context) -> str:
    if not ctx.state.get("unpushed"):
        raise Failed("no branch was recorded pushed: false")
    return f"{len(ctx.state['unpushed'])} branch(es) recorded pushed: false"


CASES = [
    Case("plus-address", "Account creation accepts a '+' address", plus_address),
    Case("side-by-side", "N brindle installations side by side share no state", side_by_side),
    Case("baseline-build", "Propose, share, sign off, build, merge: author's board to Shipped", baseline_build,
         cost=WORKERS),
]
CASES += ownership_cases()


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
