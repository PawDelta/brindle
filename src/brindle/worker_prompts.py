"""Every prompt a worker stops on, classified and routed by brindle.

A worker's CLI can stop on its own permission prompt (a command, an edit, a
sandbox escalation: when brindle's hook isn't in the way), a trust dialog,
a menu or confirmation, or a question it ended its turn on. Each used to
reach its supervisor, and through the Inbox the person, as the bottom of the
worker's pane pasted in. Now one path handles them all:

``classify`` reads the pane into a ``Prompt``: its kind, what it asks for,
and its options. Each CLI's prompts have their own parser (PARSERS); a new
kind is one more parser and, if it routes differently, one more branch in
``route``.

``route`` decides it, once per prompt and spell of waiting (an
``agent_marks`` row, MARK), and says where it stands:

- a permission is decided as its CLI's hook would decide it (agents.
  codex_policy_decision): what the rules allow, or deny with the policy on,
  is answered in the pane, where its menu is one brindle can answer
  (``Prompt.keys``); anything else is its supervisor's (answer_permission,
  as a hook's ask), then the person's;
- a menu, confirmation or question is its supervisor's, as a structured
  message: the question and the numbered options, never the pane; a trust
  dialog is the person's at once, and its supervisor is told;
- the person gets only what a rule leaves to them, what the supervisor
  escalates or leaves unanswered, or what has no live supervisor: one
  sentence (``sentence``), with Allow and Deny where brindle can answer it.

The pane is answered only with arrow keys and Enter, and Enter only once a
fresh look shows the same prompt with the chosen option selected, under the
pane's delivery lock. A trust dialog raised mid-task is never answered: it
may be the agent's own attempt to widen its access.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from dataclasses import dataclass

from brindle import permission_routing, prompt_answer, tmux
from brindle.db import DB, Agent

log = logging.getLogger("brindle.worker_prompts")

MARK = "worker-prompt"
PREFIX = "pane-"          # request ids of permissions read off a pane
CAPTURE_LINES = 60
MAX_MOVES = 6
MAX_WRAPPED = 3           # lines one menu option may wrap onto
DECIDING_EXPIRES = 120.0  # a claim this old whose decision never landed is the person's
ROUTED_WITHIN = 10.0      # a wait older than this that no sweep has routed is the person's
KINDS = ("permission", "trust", "menu", "question", "unknown")
CHOICES = {"allow": "allow", "allow_once": "allow", "supervisor_allow": "allow",
           "deny": "deny", "supervisor_deny": "deny"}
# The one option each answer may pick: never "don't ask again", "always", "for this session"
# or "block this host in the future" (Codex's network approval): an answer is for this request only.
TARGET = {"allow": re.compile(r"(?i)^(?:yes|allow)(?:,?\s*(?:proceed|(?:just\s+this\s+)?once))?\s*(?:\(\w+\))?$"),
          "deny": re.compile(r"(?i)^(?:no|deny|reject)\b(?!.*\b(?:always|again|future|block)\b)")}
BY = {"policy": "by brindle's permission rules", "supervisor": "by your supervisor", "person": "by the person"}
LABEL = {"claude": "Claude", "codex": "Codex", "antigravity": "Antigravity", "opencode": "OpenCode",
         "native": "brindle"}
CURSOR = "❯›>▸→"
OPTION = re.compile(rf"^\s*([{CURSOR}]\s*)?(\d+)[.)]\s+(\S.*?)\s*$")
FOOTER = re.compile(r"(?i)press enter|esc to cancel|enter to (?:confirm|select)|↑/↓|tab to")
TRAILER = re.compile(rf"^\s*$|^[\s─━╭╮╰╯]+$|^\s*[{CURSOR}]\s*$|⏵⏵|⏸|\? for shortcuts|\d+% context left")


@dataclass(frozen=True)
class Prompt:
    kind: str                 # KINDS
    provider: str
    question: str = ""        # the prompt's own question, one line
    target: str = ""          # a permission's command, file or path, as shown
    action: str = ""          # a permission's: "run", "edit", "reach" (a network host) or "use"
    reason: str = ""          # the agent's stated reason (Codex): the model's words, never trusted
    exact: bool = False       # ``target`` reads exactly as it will run: the rules may decide it
    options: tuple = ()       # (number, text, selected) per menu line
    keys: bool = False        # a vertical menu with a cursor: brindle can answer it
    sandbox: bool = False     # a Codex sandbox escalation

    @property
    def key(self) -> str:
        return hashlib.sha256("\0".join((self.kind, self.question, self.target, self.reason,
                                         *(t for _, t, _ in self.options))).encode()).hexdigest()

    @property
    def request_id(self) -> str:
        return PREFIX + self.key[:16]


# -- classify -------------------------------------------------------------------------------


def _lines(screen: str) -> list[str]:
    """``screen``'s lines without colours or box borders (Claude draws its prompts in a box)."""
    return [re.sub(r"[\s│┃╭╮╰╯]+$", "", re.sub(r"^\s*[│┃]", "", ln)) for ln in prompt_answer.plain(screen).splitlines()]


def _menu(lines: list[str]) -> tuple[int, tuple] | None:
    """The numbered menu ending ``lines``: where it starts and its options.
    Below it only a footer, a rule or an empty input box may follow, so a
    menu answered long ago, with the transcript gone on past it, is none.
    An option too long for the pane goes on in indented lines under it
    (Codex's "don't ask again for commands that start with `…`"): those are
    part of its text, not the end of the menu."""
    end = len(lines)
    while end and (TRAILER.search(lines[end - 1]) or FOOTER.search(lines[end - 1])):
        end -= 1
    start, options, wrapped, at = end, [], [], end
    while at:
        line = lines[at - 1]
        m = OPTION.match(line)
        if m:
            options.insert(0, (int(m[2]), " ".join((m[3], *wrapped)), bool(m[1])))
            start, wrapped = at - 1, []
        elif line.strip() and line[:1].isspace() and len(wrapped) < MAX_WRAPPED and not FOOTER.search(line):
            wrapped.insert(0, line.strip())
        else:
            break
        at -= 1
    numbers = [n for n, _, _ in options]
    if len(options) < 2 or numbers != list(range(numbers[0], numbers[0] + len(numbers))):
        return None
    return start, tuple(options)


# A heading only as its own line's start: the same words inside the model's Reason are not one.
CODEX_ASK = re.compile(r"(?:Would you like to (?:run the following command|make the following edits"
                       r"|grant these permissions|send input to)|Do you want to approve network access to)")
CODEX_HOST = re.compile(r"^Do you want to approve network access to \"([^\"]+)\"\?$")
# The network menu's own choices, by their fixed start: never words a command prefix quotes later on.
HOST_OPTION = re.compile(r"(?i)^(?:yes,\s*just this once|yes,\s*and allow this host\b|no,\s*and block this host\b)")


def _transcript(line: str) -> bool:
    """A transcript line (``• Running …``): text at the left edge, not a menu cursor."""
    return bool(line[:1].strip()) and line[0] not in CURSOR


def _reason_between(lines: list[str]) -> bool:
    """Whether ``lines``, after one heading and before another, are that first prompt's own body
    running on into a Reason: a Reason field and no transcript line."""
    return (any(ln.strip().startswith("Reason:") for ln in lines)
            and not any(_transcript(ln) for ln in lines))


def _codex(lines: list[str], provider: str) -> Prompt | None:
    at = [i for i, ln in enumerate(lines) if CODEX_ASK.match(ln.strip())]
    if not at:
        return None
    menu = _menu(lines[at[-1]:])
    if menu is None:
        return None
    start, options = menu
    head, question = lines[at[-1] + 1:at[-1] + start], lines[at[-1]].strip()
    host = CODEX_HOST.match(question)
    host_menu = any(HOST_OPTION.match(t) for _, t, _ in options)
    command = any(ln.strip().startswith("$ ") for ln in head)
    # The model's words come after its prompt's own "Reason:" line, inside the prompt Codex draws
    # indented (only the transcript starts at the left edge). A last heading with an earlier one's
    # Reason above it and no transcript between them is those words, not the prompt.
    inside = any(_reason_between(lines[i + 1:at[-1]]) for i in at[:-1])
    if inside or bool(host) != host_menu or (command and "run the following command" not in question):
        # Which request an answer would approve isn't sure, so brindle never presses it.
        return Prompt("permission", provider, "Codex asks for approval", options=options)
    if host:
        reason = " ".join(ln.strip().removeprefix("Reason:").strip() for ln in head if ln.strip())
        return Prompt("permission", provider, question, host[1], "reach", reason, options=options, keys=True)
    if "run the following command" not in question:
        target = " ".join(ln.strip() for ln in head if ln.strip() and not ln.strip().startswith("Reason:"))
        return Prompt("permission", provider, question, target, "edit" if "edits" in question else "use",
                      options=options, keys=True)
    starts = [i for i, ln in enumerate(head) if ln.strip().startswith("$ ")]
    if not starts:
        return None
    # The command is everything from its "$ " line to the menu, blank lines
    # included: a later line is still part of what Enter would run.
    block = [ln.strip() for ln in head[starts[0]:]]
    block[0] = block[0][2:]
    while block and not block[-1]:
        block.pop()
    reason, field = [], None
    for ln in head[:starts[0]]:
        text = ln.strip()
        if not text:
            field = None
        elif text.startswith("Reason:"):
            reason = [text.removeprefix("Reason:").strip()]
            field = reason
        elif field is not None:
            field.append(text)
    # Exact only as one line, the only "$ " on screen: anything else may be more than the rules see.
    return Prompt("permission", provider, question, "\n".join(block), "run", " ".join(reason),
                  len(block) == 1 and len(starts) == 1, options, keys=True, sandbox=True)


CLAUDE_ASK = re.compile(r"Do you want to (?:proceed|make this edit[^?]*|create [^?]*|allow[^?]*)\?")
CLAUDE_HEADER = re.compile(r"^(Bash command|Edit file|Create file|Write file|Read file|Fetch|Web fetch|Tool use|MCP)\b",
                           re.I)


def _claude(lines: list[str], provider: str) -> Prompt | None:
    at = [i for i, ln in enumerate(lines) if CLAUDE_ASK.search(ln)]
    if not at:
        return None
    menu = _menu(lines[at[-1]:])
    options = menu[1] if menu else ()    # no menu drawn (yet): read, never answered
    head = lines[:at[-1]]
    header = max((i for i, ln in enumerate(head) if CLAUDE_HEADER.match(ln.strip())), default=None)
    body = [ln.strip() for ln in head[header + 1:]] if header is not None else []
    target = next((t for t in body if t), "")
    kind = head[header].strip().lower() if header is not None else ""
    action = "run" if kind.startswith("bash") else "edit" if kind.split()[0:1] in (["edit"], ["create"], ["write"]) else "use"
    # The command box can carry a description under the command: never exact.
    return Prompt("permission", provider, lines[at[-1]].strip(), target, action, options=options,
                  keys=any(selected for _, _, selected in options))


def _antigravity(lines: list[str], provider: str) -> Prompt | None:
    at = [i for i, ln in enumerate(lines) if "Requesting permission for" in ln]
    if not at:
        return None
    first = lines[at[-1]].split("Requesting permission for", 1)[1].strip().lstrip(":").strip()
    body = []
    for ln in lines[at[-1] + 1:]:
        text = ln.strip()
        if not text or re.search(r"\?$|^yes\s*/\s*no$|esc to cancel", text, re.I):
            break
        body.append(text)
    question = next((ln.strip() for ln in lines[at[-1]:] if ln.strip().endswith("?")), "Allow this?")
    target = "\n".join(body) or first
    action = "run" if "command" in question.lower() else "use"
    return Prompt("permission", provider, question, target, action, exact=len(body) == 1,
                  options=((1, "Yes", False), (2, "No", False)))


def _opencode(lines: list[str], provider: str) -> Prompt | None:
    at = [i for i, ln in enumerate(lines) if re.search(r"Permission required|Allow once\s+Allow always\s+Reject", ln)]
    if not at:
        return None
    start = next((i for i, ln in enumerate(lines) if "Permission required" in ln), at[-1])
    body = [ln.strip() for ln in lines[start + 1:] if ln.strip() and not re.search(r"Allow once|Reject", ln)]
    command = next((t[2:] for t in body if t.startswith("$ ")), "")
    target = command or next(iter(body), "")
    return Prompt("permission", provider, "Permission required", target, "run" if command else "use",
                  options=((1, "Allow once", False), (2, "Allow always", False), (3, "Reject", False)))


TRUST = re.compile(r"(?i)\btrust (?:this|the files in this|the contents of this) (?:folder|project|workspace)"
                   r"|one you trust|Trust this folder\?")


def _trust(lines: list[str], provider: str) -> Prompt | None:
    # A dialog is below anything the agent said: a quoted phrase higher up is not one.
    said = max((i for i, ln in enumerate(lines) if ln.startswith(("⏺", "•", "●"))), default=-1)
    lines = lines[said + 1:]
    if not TRUST.search("\n".join(lines)):
        return None
    menu = _menu(lines)
    if menu and not (any(selected for _, _, selected in menu[1])
                     and any(re.search(r"(?i)\b(exit|quit)\b", text) for _, text, _ in menu[1])):
        return None     # a dialog has its cursor on a choice and offers a way out; a question doesn't
    question = next((ln.strip() for ln in lines if TRUST.search(ln)), "Trust this folder?")
    return Prompt("trust", provider, question, options=menu[1] if menu else ())


def _question(lines: list[str], provider: str) -> Prompt | None:
    """A numbered question (prompt_answer._numbered_question), or another menu
    brindle's sweeps take for a live prompt (prompt_answer.looks_like_prompt)."""
    tail = "\n".join(lines)
    menu = _menu(lines)
    if menu is not None:
        start, options = menu
        question = prompt_answer.menu_question_text(lines[:start])
        question = re.sub(r"^[⏺•●]\s*", "", question)
        kind = "question" if prompt_answer._numbered_question(tail) else "menu"
        return Prompt(kind, provider, question, options=options, keys=any(s for _, _, s in options))
    if prompt_answer.looks_like_prompt(tail):
        question = next((re.sub(r"^[⏺•●]\s*", "", ln.strip()) for ln in reversed(lines)
                         if ln.strip() and not FOOTER.search(ln) and not re.match(rf"^\s*[{CURSOR}]", ln)), "")
        return Prompt("menu", provider, question)
    return None


# Each CLI's own permission prompts first, then what any CLI can show.
PARSERS = {"codex": (_codex,), "claude": (_claude,), "antigravity": (_antigravity,), "opencode": (_opencode,)}
SHARED = (_trust, _question)


def classify(provider: str, screen: str, brief: str = "") -> Prompt | None:
    """What ``screen``, a worker's pane, is waiting on, or None when it isn't
    waiting on anything brindle can see (busy, ready for input, the brief)."""
    from brindle.providers import get_provider

    if prompt_answer.brief_draft(screen, brief):
        return None
    tail = "\n".join(prompt_answer._tail(prompt_answer._past_brief(screen, brief), 40))
    if prompt_answer.pane_busy(tail):
        return None
    lines = _lines(tail)
    for parse in (*PARSERS.get(provider, ()), *SHARED):
        prompt = parse(lines, provider)
        if prompt is not None:
            return prompt
    try:
        asking = get_provider(provider).tool_permission(tail)
    except KeyError:
        asking = False
    if asking:
        return Prompt("permission", provider, "Permission requested")
    if prompt_answer.blocking_prompt(screen, provider, brief):
        return Prompt("unknown", provider)
    return None


# -- words ----------------------------------------------------------------------------------


def _one_line(text: str, width: int | None = 300) -> str:
    text = " ".join(prompt_answer.redact(text).split())
    return text if width is None or len(text) <= width else text[: width - 1] + "…"


def who(db: DB, agent: Agent) -> str:
    ws = db.get_workspace(agent.workspace_id)
    label = LABEL.get(agent.provider, agent.provider.capitalize())
    return f"The {label} worker on branch {ws.branch}" if ws else f"A {label} worker"


def sentence(db: DB, agent: Agent, prompt: Prompt, *, width: int | None = 300) -> str:
    """What the person reads: who asks, for what, and why, in one sentence."""
    return f"{who(db, agent)} {predicate(prompt, width=width)}"


def predicate(prompt: Prompt, *, width: int | None = 300) -> str:
    """``sentence`` after who asks: what the app shows beside the worker's name."""
    why = _one_line(prompt.reason, width).rstrip(".?!")
    because = f", saying “{why}”" if why else ""
    if prompt.kind == "permission":
        if not prompt.target:
            return "is waiting on a permission prompt brindle can't read; open its terminal to see what it asks."
        verb = {"run": "run", "edit": "edit", "reach": "reach"}.get(prompt.action, "use")
        where = " outside its sandbox" if prompt.sandbox else ""
        return f"wants to {verb} {_one_line(prompt.target, width)}{where}{because}."
    if prompt.kind == "trust":
        return "is asking whether to trust a folder, which brindle never answers for a running worker."
    question = _one_line(prompt.question, width).rstrip(".:")
    if not question:
        return "is waiting on a prompt brindle can't read; open its terminal to see it."
    choices = ", ".join(_one_line(t, 60) for _, t, _ in prompt.options[:6])
    return f"asks “{question}”" + (f" (options: {choices})." if choices else ".")


def _note_head(db: DB, agent: Agent, prompt: Prompt) -> str:
    """A supervisor note's first line, the one its chat shows: which worker, what it waits on."""
    ws = db.get_workspace(agent.workspace_id)
    where = f" on branch `{ws.branch}`" if ws else ""
    what = {"trust": "a trust dialog", "menu": "a menu", "question": "a question",
            "permission": "a permission prompt", "unknown": "a prompt brindle can't read"}[prompt.kind]
    return f"[brindle] Worker {agent.id} ({agent.profile}){where} is waiting on {what}: {sentence(db, agent, prompt)}"


def card_token(agent: Agent, prompt: Prompt, screen: str) -> str | None:
    """What names the person's Inbox card for ``prompt``, in this spell of
    waiting (permission_routing.card_ref "prompt"): a question menu's own token
    (service.inbox._pane_question), else, for a menu or question, its "waiting"
    card's. None for anything else: no card of the person's is named by it."""
    menu = prompt_answer.question_menu(screen) if screen else None
    if menu is not None:
        return menu.token(agent.status_since)
    if prompt.kind not in ("menu", "question"):
        return None
    return hashlib.sha256(f"{prompt.request_id}\0{_since(agent)!r}".encode()).hexdigest()[:16]


def supervisor_note(db: DB, agent: Agent, prompt: Prompt, screen: str = "") -> str:
    """The structured message its supervisor gets for a prompt that isn't a
    permission it can answer with answer_permission. ``screen``: shown,
    redacted, only for a prompt brindle couldn't read."""
    lines = [_note_head(db, agent, prompt)]
    if prompt.options:
        lines.append("Options:\n" + "\n".join(f"  {n}. {_one_line(t, 120)}" for n, t, _ in prompt.options))
    if prompt.kind == "unknown" and screen.strip():
        shown = [ln for ln in prompt_answer._tail(screen, 12) if ln.strip()]
        lines.append("What its screen shows:\n" + prompt_answer.redact("\n".join(shown)))
    token = card_token(agent, prompt, screen)
    ref = (f" Pass ref=\"{permission_routing.card_ref(agent, token, 'prompt')}\" and brindle hands them this "
           "prompt's own card instead of a second one." if token else "")
    how = {"question": "If it is a task question, answer it with send_message; otherwise requeue its task or "
                       "remove its workspace.",
           "trust": "Only the person can answer a worker's folder trust dialog. "
                    "Requeue its task or remove its workspace if it shouldn't wait.",
           }.get(prompt.kind, "brindle can't pick an option for it: send it guidance with send_message, requeue its "
                              "task, or ask the person with need_user if only they can decide." + ref)
    lines.append(how)
    return "\n\n".join(lines)


# -- route ----------------------------------------------------------------------------------


def _since(agent: Agent) -> float:
    return agent.status_since or agent.created_at


def _mark(db: DB, agent: Agent) -> dict | None:
    raw = db.mark(agent.id, MARK)
    return json.loads(raw) if raw else None


def _ours(mark: dict | None, agent: Agent, prompt: Prompt) -> bool:
    return bool(mark) and mark["key"] == prompt.key and mark["since"] == _since(agent)


def _set(db: DB, agent: Agent, mark: dict) -> None:
    db.set_mark(agent.id, MARK, json.dumps(mark))


def _capture(agent: Agent, *, strict: bool = False) -> str | None:
    from brindle import agents

    try:
        return tmux.capture(agent.tmux_window, lines=CAPTURE_LINES, server=agents.server_of(agent))
    except tmux.TmuxError:
        if strict:
            raise
        return None


def _brief(db: DB, agent: Agent) -> str:
    row = db.conn.execute("SELECT submitted_prompt FROM launch_health WHERE agent_id=?", (agent.id,)).fetchone()
    return (row["submitted_prompt"] if row else None) or agent.task or ""


def current(db: DB, agent: Agent, screen: str | None = None) -> Prompt | None:
    """What ``agent``'s pane is waiting on now."""
    screen = _capture(agent) if screen is None else screen
    return classify(agent.provider, screen or "", _brief(db, agent))


def _supervisor(db: DB, agent: Agent) -> Agent | None:
    from brindle import agents

    if not agent.parent_id or agent.parent_id == agent.id:
        return None
    sup = db.get_agent(agent.parent_id)
    if sup is None or agents._closed(sup) or not agents.runs_process(sup):
        return None
    return sup


def route(db: DB, agent: Agent, screen: str | None = None, prompt: Prompt | None = None) -> str | None:
    """Decide what waiting worker ``agent``'s pane shows, once per prompt and
    spell of waiting, and say where it stands: "answered" (by the rules),
    "supervisor" (its supervisor's), "person", or "hook" (a permission
    brindle's hook already routed); None when it isn't a waiting worker or
    its pane shows nothing to answer. The first process to claim it acts."""
    from brindle import agents

    if (agent.status != "waiting" or not agent.tmux_window or not agent.parent_id or agent.headless
            or agent.mode not in agents.REPORTING_MODES):
        return None
    if screen is None:
        screen = _capture(agent) or ""
    if prompt is None:
        prompt = current(db, agent, screen)
    if prompt is None or db.get_workspace(agent.workspace_id) is None:
        return None
    fresh_agent = db.get_agent(agent.id)
    if (fresh_agent is None or fresh_agent.status != "waiting"
            or _since(fresh_agent) != _since(agent) or fresh_agent.tmux_window != agent.tmux_window):
        return None
    if prompt.kind == "permission" and (agent.provider == "opencode" or any(
            row["channel"] != "answered" and row["answer"] is None
            for row in db.permission_requests_of(agent.id))):
        # Its hook recorded the request and routed it (agents.permission_request_decision), or,
        # for OpenCode, brindle's plugin hands every ask of OpenCode's to opencode.permission_ask.
        return "hook"
    raw = db.mark(agent.id, MARK)
    mark = json.loads(raw) if raw else None
    if _ours(mark, agent, prompt):
        return _stage(db, agent, mark)
    db = db.writer   # Inbox reads claim and route prompts on the reader's writer.
    fresh = {"key": prompt.key, "since": _since(agent), "kind": prompt.kind, "stage": "deciding", "at": time.time(),
             "sentence": sentence(db, agent, prompt)}
    if not db.swap_mark(agent.id, MARK, raw, json.dumps(fresh)):
        return _stage(db, agent, _mark(db, agent))   # another process claimed it first
    try:
        if prompt.kind == "permission":
            return _route_permission(db, agent, prompt, fresh)
        return _route_other(db, agent, prompt, fresh, screen)
    except BaseException:
        # Unclaimed again, so the next sweep routes it (a send that failed, say).
        db.set_mark(agent.id, MARK, raw)
        raise


def _route_other(db: DB, agent: Agent, prompt: Prompt, fresh: dict, screen: str = "") -> str:
    """A trust dialog, menu, question or unreadable prompt: its supervisor's, as a structured message.
    A trust dialog with choices goes to the person at once. A menu or unreadable prompt goes to them
    when the supervisor's time is up. A task question stays the supervisor's."""
    from brindle import agents
    from brindle.config import load_repo_config

    won, previous = db.claim_note(agent.id, _since(agent))
    if won:     # queued for a supervisor that isn't running now, as any message to it is
        body = supervisor_note(db, agent, prompt, screen)
        try:
            agents.send_message(db, agent.parent_id, body, sender_id=agent.id)
        except agents.AgentError:
            db.enqueue(agent.parent_id, body, agent.id)
        except Exception:
            db.release_note(agent.id, _since(agent), previous)
            raise
    if _supervisor(db, agent) is None:
        _set(db, agent, {**fresh, "stage": "person"})    # nobody running will answer it
        return "person"
    seconds = load_repo_config(db.get_workspace(agent.workspace_id).repo_root).permission_supervisor_hold_seconds
    if prompt.kind == "question":
        _set(db, agent, {**fresh, "stage": "supervisor"})
        return "supervisor"
    # Only a real dialog, with its choices: a transcript quoting the phrase waits its turn.
    if (prompt.kind == "trust" and prompt.options) or seconds <= 0:
        return _to_person(db, agent, prompt, fresh)
    _set(db, agent, {**fresh, "stage": "supervisor", "until": time.time() + seconds})
    return "supervisor"


def _decide(db: DB, agent: Agent, prompt: Prompt):
    """The policy's word on a command ``prompt`` asks to run, as Codex's hook would have it."""
    from brindle import agents, permissions
    from brindle.config import load_repo_config
    from brindle.profiles import profile_rules_for

    ws = db.get_workspace(agent.workspace_id)
    cfg = load_repo_config(ws.repo_root)
    if not (prompt.exact and prompt.action == "run" and prompt.keys):
        return permissions.Decision("ask", "brindle can't read this request exactly enough to decide it"), cfg
    # A reviewer with the policy off gets what its allowed_tools cover and nothing else, as its hook does.
    review_only = cfg.permission_policy != "on" and agent.mode == "review"
    decision = agents.codex_policy_decision(agent, ws, cfg, [_request(db, agent, prompt)],
                                            profile_rules_for(agent.profile, ws.repo_root),
                                            agents._session_of(db, agent), review_only=review_only)
    if decision.decision == "deny" and cfg.permission_policy != "on":
        # The person turned brindle's rules off: only what they allow answers by itself.
        decision = permissions.Decision("ask", decision.reason, decision.rule)    # its rule may make it the person's alone
    return decision, cfg


def _request(db: DB, agent: Agent, prompt: Prompt):
    from brindle import permissions

    ws = db.get_workspace(agent.workspace_id)
    return permissions.Request(agent.provider, "bash" if prompt.action == "run" else "other",
                               "Bash" if prompt.action == "run" else "Tool", cwd=ws.path, worktree=ws.path,
                               repo_root=ws.repo_root, command=prompt.target or None, agent=agent.id)


def _route_permission(db: DB, agent: Agent, prompt: Prompt, fresh: dict) -> str | None:
    from brindle import permission_routing, permissions
    from brindle.config import load_repo_config

    try:
        decision, cfg = _decide(db, agent, prompt)
    except Exception:  # noqa: BLE001 - a broken policy decides nothing: an ask
        log.exception("brindle: couldn't decide %s's prompt", agent.id)
        decision = permissions.Decision("ask", "brindle couldn't check it against its rules")
        cfg = load_repo_config(db.get_workspace(agent.workspace_id).repo_root)
    _note(db, agent, prompt, decision)
    if decision.decision in ("allow", "deny"):
        if press(db, agent, prompt, decision.decision, decision.reason, by="policy"):
            return "answered"
        shown = current(db, agent)
        if shown is None or shown.key != prompt.key:
            _set(db, agent, {**fresh, "stage": "gone"})
            return None     # answered or withdrawn meanwhile: nothing is left to route
    # Its supervisor's first, as a hook's ask is; the person's once it escalates or its time is up.
    supervisor = permission_routing.supervisor_for(db, agent, decision)
    seconds = cfg.permission_supervisor_hold_seconds
    why = decision.reason.removesuffix("; asking the user")
    if prompt.sandbox:
        why += "; Codex asks at its own prompt to run it outside its sandbox"
    if prompt.reason:
        why += f" (its reason: {_one_line(prompt.reason)})"
    if supervisor is not None and seconds > 0 and (
            permission_routing.ask_supervisor(db, agent, supervisor, prompt.request_id, _request(db, agent, prompt),
                                              why, seconds) if prompt.keys
            else _ask_unpressable(db, agent, supervisor, prompt, why, seconds)):
        _set(db, agent, {**fresh, "stage": "supervisor", "until": time.time() + seconds})
        return "supervisor"
    return _to_person(db, agent, prompt, fresh)


def _ask_unpressable(db: DB, agent: Agent, supervisor: Agent, prompt: Prompt, why: str, seconds: float) -> bool:
    """A permission at a prompt whose keys brindle doesn't know (Antigravity's,
    OpenCode's): its supervisor decides whether the person sees it, structured."""
    from brindle import agents

    body = (f"{_note_head(db, agent, prompt)} ({why}).\n\n"
            "brindle can't press an answer on this CLI's prompt. If the person should decide it, "
            f"answer_permission(agent_id=\"{agent.id}\", request_id=\"{prompt.request_id}\", answer=\"escalate\", "
            "reason=\"...\"); if it shouldn't run, send the worker guidance with send_message or requeue its task. "
            f"After {round(seconds)}s the person is asked.")
    try:
        agents._send_message(db, supervisor, body, None)
    except (agents.AgentError, tmux.TmuxError, OSError):
        log.info("brindle: couldn't ask supervisor %s about %s's prompt", supervisor.id, agent.id)
        return False
    return True


def _to_person(db: DB, agent: Agent, prompt: Prompt, mark: dict) -> str:
    _set(db, agent, {**mark, "stage": "person"})
    _tell_person_pending(db, agent, prompt)
    return "person"


def _tell_person_pending(db: DB, agent: Agent, prompt: Prompt) -> None:
    from brindle import bus

    # Its status stays 'waiting': this is what makes the app read again and show it.
    bus.publish_agent(db, "permission.pending", agent.id, target=prompt.target)
    permission_routing.tell_waiting_on_person(db, agent.id, sentence(db, agent, prompt),
                                              prompt.request_id if prompt.kind == "permission" else None)


def _stage(db: DB, agent: Agent, mark: dict | None) -> str | None:
    """Where a prompt already claimed stands; a supervisor's window that ran
    out hands a permission to the person."""
    if mark is None:
        return None
    if mark["stage"] == "supervisor" and "until" in mark and time.time() >= mark["until"]:
        db = db.writer
        if db.replace_mark(agent.id, MARK, json.dumps(mark), json.dumps({**mark, "stage": "person"})):
            prompt = current(db, agent)
            if prompt is not None and prompt.key == mark["key"]:
                _tell_person_pending(db, agent, prompt)
        return "person"
    return _standing(db, agent, mark)


def _standing(db: DB, agent: Agent, mark: dict) -> str:
    """``_stage``, changing nothing: whose a claimed prompt is at this moment."""
    if mark["stage"] == "supervisor" and "until" in mark and time.time() >= mark["until"]:
        return "person"
    if mark["stage"] == "supervisor" and _supervisor(db, agent) is None:
        return "person"     # its supervisor is gone: nobody else will answer it
    if mark["stage"] == "deciding" and time.time() - mark.get("at", 0) >= DECIDING_EXPIRES:
        return "person"     # whoever claimed it died deciding
    return mark["stage"]


def _note(db: DB, agent: Agent, prompt: Prompt, decision) -> None:
    from brindle import agents

    try:
        ws = db.get_workspace(agent.workspace_id)
        summary = _request(db, agent, prompt).summary()
        agents._record_permission(db, agent, ws, summary, f"{decision.decision}: {decision.reason}")
        if decision.decision != "ask":
            agents._note_decision(db, agent, ws, "bash", summary, decision)
    except Exception:  # noqa: BLE001 - bookkeeping never changes the answer
        log.exception("brindle: couldn't record %s's prompt decision", agent.id)


def with_supervisor(db: DB, agent: Agent) -> bool:
    """Whether what ``agent`` waits on is its supervisor's to answer still."""
    mark = _mark(db, agent)
    return (bool(mark) and mark["since"] == _since(agent) and mark["stage"] == "supervisor"
            and _stage(db, agent, mark) == "supervisor")


def withheld(db: DB, agent: Agent) -> bool:
    """Whether what ``agent`` waits on isn't the person's yet: a decision is
    under way (another process claimed it), its supervisor has it, or the
    rules answered it and the worker is only now moving on."""
    mark = _mark(db, agent)
    return (bool(mark) and mark["since"] == _since(agent)
            and _stage(db, agent, mark) in ("deciding", "supervisor", "answered", "gone"))


def deciding(db: DB, agent: Agent) -> bool:
    """Whether the permission waiting worker ``agent``'s pane asks for is still the
    rules' or its supervisor's to answer, or its wait is so new that no sweep has
    routed it. A read only, and bounded each way (ROUTED_WITHIN, DECIDING_EXPIRES,
    the supervisor's ``until``): one nobody decides is the person's."""
    from brindle import agents

    if (not agent.tmux_window or not agent.parent_id or agent.headless
            or agent.mode not in agents.REPORTING_MODES):
        return False    # route never takes it
    mark = _mark(db, agent)
    if not mark or mark["since"] != _since(agent):
        # Not routed yet: only a permission prompt is brindle's to decide meanwhile. A menu or question
        # is the person's at once, and a pane that can't be read is shown (fails toward showing).
        if time.time() - _since(agent) >= ROUTED_WITHIN:
            return False
        prompt = current(db, agent)
        return prompt is not None and prompt.kind == "permission"
    return mark["kind"] == "permission" and _standing(db, agent, mark) in ("deciding", "supervisor")


def described(db: DB, agent: Agent) -> str | None:
    """The sentence for what ``agent`` waits on in this spell of waiting, once routed."""
    mark = _mark(db, agent)
    return mark.get("sentence") if mark and mark["since"] == _since(agent) else None


def for_person(db: DB, agent: Agent, screen: str) -> Prompt | None:
    """The prompt on ``screen`` that is the person's to answer, after routing it."""
    prompt = current(db, agent, screen)
    if prompt is None or route(db, agent, screen, prompt) not in ("person", "hook"):
        return None
    return prompt


# -- answer ---------------------------------------------------------------------------------


def press(db: DB, agent: Agent, prompt: Prompt, choice: str, reason: str = "", by: str = "person") -> bool:
    """Answer ``prompt`` in the pane with ``choice`` (allow or deny): arrow
    keys to its option, then Enter once a fresh look shows the same prompt
    with that option selected. A deny also tells the worker why. False when
    the pane no longer shows it, or its option can't be reached."""
    from brindle import agents

    if not prompt.keys or prompt.kind != "permission":
        return False
    target = TARGET[CHOICES[choice]]
    with agents.delivery_lock(agent.id):
        fresh = db.get_agent(agent.id)
        if fresh is None or fresh.status != "waiting" or fresh.tmux_window != agent.tmux_window:
            return False
        server = agents.server_of(fresh)
        for _ in range(MAX_MOVES + 1):
            shown = current(db, fresh)
            if shown is None or shown.key != prompt.key:
                return False
            want = next((n for n, text, _ in shown.options if target.match(text)), None)
            at = next((n for n, _, selected in shown.options if selected), None)
            if want is None or at is None:
                return False
            try:
                if want == at:
                    tmux.send_keys(fresh.tmux_window, "Enter", server=server)
                    break
                tmux.send_keys(fresh.tmux_window, "Down" if want > at else "Up", server=server)
            except tmux.TmuxError:
                return False
        else:
            return False
        mark = _mark(db, fresh) or {"key": prompt.key, "since": _since(fresh), "kind": prompt.kind}
        _set(db, fresh, {**mark, "stage": "answered", "choice": CHOICES[choice], "by": by})
        # Pane approval exposes no occurrence ID. The next capture may show
        # an identical new menu, even when the command produced no output.
        db.finish_pane_permission(fresh.id)
    if CHOICES[choice] == "deny":
        why = f": {reason}" if reason else ""
        body = (f"[brindle] {_one_line(prompt.target) or 'That request'} was denied {BY.get(by, by)}{why}. "
                "Don't run it again: do without it, or ask your supervisor with the send_message tool.")
        try:
            agents.send_message(db, fresh.id, body)
        except agents.AgentError:
            db.enqueue(fresh.id, body, None)
    return True


def answer(db: DB, agent: Agent, request_id: str, choice: str, reason: str = "", by: str = "person") -> bool:
    """``choice`` to the permission ``request_id`` ``agent``'s pane shows now,
    for ``by``: the person, or its supervisor while it is theirs."""
    prompt = current(db, agent)
    if prompt is None or prompt.request_id != request_id:
        return False
    mark = _mark(db, agent)
    if by == "supervisor" and not with_supervisor(db, agent):
        return False
    if by == "person" and not (_ours(mark, agent, prompt) and _stage(db, agent, mark) == "person"):
        return False
    return press(db, agent, prompt, choice, reason, by=by)


def escalate(db: DB, agent: Agent, request_id: str, *, strict_capture: bool = False) -> bool:
    """The supervisor hands ``request_id`` to the person."""
    mark = _mark(db, agent)
    screen = _capture(agent, strict=True) if strict_capture else None
    prompt = current(db, agent, screen)
    if not with_supervisor(db, agent) or prompt is None or prompt.request_id != request_id:
        return False
    if not db.replace_mark(agent.id, MARK, json.dumps(mark), json.dumps({**mark, "stage": "person"})):
        return False
    _tell_person_pending(db, agent, prompt)
    return True
