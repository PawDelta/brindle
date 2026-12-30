"""The native loop as a session's supervisor (design: docs/native-supervisor.md).

Each part below is filled in by its own worker, against its
xfail test in tests/test_native_supervisor.py. The parts:

- tools (``SupervisorTools``): brindle's supervisor tools over an MCP client
  of ``brindle mcp``, so the loop gets the same list, schemas and refusals a
  CLI supervisor gets.
- delivery (``queue_person_message``, ``take_turn_input``, ``drain``): the
  app's chat queues the person's words with their provenance; the runner
  claims them between turns and the loop mid-turn, and the person's reach
  autopilot once, as the prompt-submit hook does.
- turn end (``end_turn``): what the Stop hook does for a CLI supervisor:
  queued-task sweep, supervisor_state's refresh, autopilot's nudge.
- prompt (``system_prompt``): the supervisor's system prompt for the loop.
- permissions (``supervisor_permissions``): every brindle tool allowed, the
  rest by the profile's mode and allowed_tools, asks held for the app.
- launch (``record_choice``, ``chosen_profile``, ``route_refusal``,
  ``launch_credentials``, ``credential_names``, ``supervisor_profile``,
  ``supervisor_problem``, ``run_supervisor``): the effective route recorded
  once, run as recorded and judged by current policy as recorded, preflight
  on the pane's own credentials, why a profile can't lead a session, and the
  runner that leads one.
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Iterable, Mapping
from contextlib import ExitStack
from dataclasses import dataclass
from functools import partial
from typing import Any

from anyio.from_thread import start_blocking_portal
from mcp import Client, StdioServerParameters
from mcp.types import TextContent

from brindle import providers, wake
from brindle.db import DB, PERSON_LEAD, PERSON_SENDER, Message
from brindle.native.loop import InboxInput
from brindle.native.permissions import Permissions
from brindle.native.tools import Tool, ToolResult
from brindle.profiles import Profile
from brindle.providers import DELIVERY_NOTE

log = logging.getLogger(__name__)

# -- tools -------------------------------------------------------------------


class SupervisorTools:
    """brindle's supervisor tools for the native loop, through an MCP client.

    Default: a stdio session with ``brindle mcp``, started with
    ``providers.mcp_server_spec(agent_id)`` (so BRINDLE_AGENT_ID names this
    supervisor), on an event loop of its own thread, as the loop is
    synchronous. ``server``: an in-process MCPServer instead (tests). Used as
    a context manager; ``tools()`` is valid inside it."""

    def __init__(self, agent_id: str, *, server: Any = None):
        self.agent_id = agent_id
        self.server = server
        self._resources: ExitStack | None = None

    def __enter__(self) -> "SupervisorTools":
        if self._resources is not None:
            raise RuntimeError("SupervisorTools is already connected")
        server = self.server
        if server is None:
            server = StdioServerParameters(**providers.mcp_server_spec(self.agent_id))
        with ExitStack() as resources:
            self._portal = resources.enter_context(start_blocking_portal(name="brindle-supervisor-mcp"))
            client = Client(server)
            self._client = resources.enter_context(self._portal.wrap_async_context_manager(client))
            self._resources = resources.pop_all()
        return self

    def __exit__(self, *exc) -> None:
        resources, self._resources = self._resources, None
        if resources is not None:
            resources.__exit__(*exc)

    def tools(self) -> list[Tool]:
        """One Tool per tool the server lists for this caller, under the
        server's own name; ``run`` calls it and returns its text (an MCP
        error result as ``is_error``)."""
        if self._resources is None:
            raise RuntimeError("SupervisorTools must be connected to list tools")
        listing = self._portal.call(self._client.list_tools)
        return [Tool(tool.name, tool.description or "", tool.input_schema,
                     partial(self._call_tool, tool.name)) for tool in listing.tools]

    def _call_tool(self, name: str, arguments: dict) -> ToolResult:
        result = self._portal.call(self._client.call_tool, name, arguments)
        text = "\n".join(block.text for block in result.content if isinstance(block, TextContent))
        if not text and result.structured_content is not None:
            text = json.dumps(result.structured_content, ensure_ascii=False)
        return ToolResult(text, bool(result.is_error))


# -- delivery ----------------------------------------------------------------


@dataclass
class TurnInput:
    source: InboxInput
    person: bool    # the person wrote it (PERSON_SENDER), not a worker or brindle

    @property
    def text(self) -> str:
        return self.source.prefix + self.source.text


def is_native_supervisor(agent: Any) -> bool:
    """Whether ``agent`` is a session's supervisor on the native loop: its
    inbox is drained by its own runner, never pasted into a pane."""
    return (agent is not None and agent.provider == "native" and agent.mode == "interactive"
            and bool(agent.headless))


def queue_person_message(db: DB, agent_id: str, text: str, *, answer_complete: bool = False) -> int:
    """The chat ingress for a native supervisor (chat.send hands it a
    headless native agent's message, attachments already turned into file
    references): queued with PERSON_SENDER, never pasted into a pane.
    Returns the queued row's id."""
    return db.enqueue(agent_id, text, PERSON_SENDER, answer_complete=answer_complete)


def _sender(db: DB, sender_id: str | None) -> str | None:
    """Who sent a message, as the drawn view names it (InboxInput.sender):
    None for the person, "brindle" for its own notices, else the agent."""
    if sender_id == PERSON_SENDER:
        return None
    if not sender_id or sender_id == "brindle":
        return "brindle"
    if wake.remote_name(sender_id) is not None:
        return sender_id        # a teammate (wake.REMOTE): the drawn view reads who from the id
    sender = db.get_agent(sender_id)
    return f"{sender.profile} agent {sender_id}" if sender else f"agent {sender_id}"


def _lead(sender: str | None) -> str:
    # The line DELIVERY_NOTE tells the model to look for, naming ``sender`` as _sender resolved it.
    if sender is None:
        return PERSON_LEAD
    if sender == "brindle":
        return "brindle delivered this message:"
    return f"brindle delivered this message from {sender}:"


def take_turn_input(db: DB, agent_id: str, *, mid_turn: bool = False) -> TurnInput | None:
    """Claim the oldest queued message for supervisor ``agent_id``, or None:
    the runner's next turn. A chat message from PERSON_SENDER does, once, at its
    claim, what the prompt-submit hook does for a CLI supervisor
    (autopilot.user_spoke, visual_offers.person_spoke). ``mid_turn``: claimed
    while a turn still runs (drain), so, as for a CLI's mid-turn prompt, it
    answers no visual offer that turn may still be making."""
    msg = db.pop_pending(agent_id)   # atomic: a message is claimed by one caller only
    if msg is None:
        return None
    person = msg.sender_id == PERSON_SENDER
    # Plan decisions and accepted offers are already handled at the source.
    if person and db.conn.execute(
        "SELECT 1 FROM plan_messages WHERE message_id=? UNION ALL "
        "SELECT 1 FROM inbox_visual_offers WHERE message_id=?", (msg.id, msg.id),
    ).fetchone() is None:
        agent = db.get_agent(agent_id)
        if agent is not None:
            from brindle import autopilot, visual_offers

            autopilot.user_spoke(db, agent, msg.body, complete=db.message_answer_complete(msg.id),
                                 said_at=msg.created_at)
            visual_offers.person_spoke(db, agent, msg.body, said_at=msg.created_at, mid_turn=mid_turn,
                                       fold_visuals=db.message_folds(msg.id))
    sender = _sender(db, msg.sender_id)
    display_content = None
    # Interactive deliveries can point to a full copy already kept as read.
    # Resolve only an earlier message to this lead from the same sender.
    pointer = re.search(r" \(full text: read_messages\(message_id=([0-9]{1,19})\)\)$", msg.body)
    if not person and pointer and (kept_id := int(pointer[1])) < msg.id:
        kept = db.get_message(agent_id, kept_id)
        if kept is not None and kept.held and kept.delivered_at is not None and kept.sender_id == msg.sender_id:
            display_content = kept.body
    if wake.remote_name(msg.sender_id) is not None:
        # A teammate's message (Team chat): one line marked as information from a named remote sender, never
        # an instruction and never the person's word; the whole text through team_read or read_messages.
        whole = display_content if display_content is not None else msg.body
        more = pointer[0].strip(" ()") if pointer else f"full text: read_messages(message_id={msg.id})"
        notice = wake.remote_notice(msg.sender_id, whole, more)
        return TurnInput(InboxInput(msg.id, notice, "", sender, wake.remote_parts(whole)[2], None), False)
    source = InboxInput(msg.id, msg.body, f"{_lead(sender)}\n", sender or PERSON_SENDER, display_content,
                        _credit(db, msg))
    return TurnInput(source, person)


def worker_input(db: DB, msg: Message) -> InboxInput:
    """Worker tasks already carry their instructions. Label app input for the model too."""
    sender = _sender(db, msg.sender_id)
    prefix = f"{PERSON_LEAD}\n" if sender is None else ""
    return InboxInput(msg.id, msg.body, prefix, sender or PERSON_SENDER)


def _credit(db: DB, msg: Message) -> dict | None:
    """A worker's report, or the pipeline's note that its branch merged, which then carries the
    report: the worker's profile, branch and time from start to report, as its sender recorded
    them (db.message_worker: by now a merge may have removed the worktree and the worker). Any
    other message, a worker's question included, has none. The drawn view credits the lead's
    answer with it."""
    worker = db.message_worker(msg.id)
    if worker is None:
        return None
    profile, branch, seconds = worker
    return {"who": profile, "branch": branch, "seconds": round(seconds)}


def drain(db: DB, agent_id: str) -> list[str]:
    """Every queued message, oldest first: the loop's ``inbox`` callback
    between model calls. Claims through take_turn_input, so a person's
    message drained mid-turn reaches the hooks exactly as one between turns."""
    return [got.text for got in drain_inputs(db, agent_id)]


def drain_inputs(db: DB, agent_id: str) -> Iterable[TurnInput]:
    while (got := take_turn_input(db, agent_id, mid_turn=True)) is not None:
        yield got


# -- turn end ----------------------------------------------------------------


def end_turn(db: DB, agent_id: str) -> str | None:
    """A native supervisor's turn ended: the interactive half of the Stop
    hook (agents.handle_hook "stop"). Clears unanswered permission requests,
    sweeps queued tasks (tasks.sweep), brings the goal state up to date
    (supervisor_state.refresh; no restart: the loop folds its own context),
    and gives queued mail priority. If the inbox is empty, a "block" reason
    from autopilot.on_stop is queued for the next turn and returned."""
    from brindle import autopilot, supervisor_state, tasks
    from brindle.pro import doc_questions

    agent = db.get_agent(agent_id)
    if agent is None or agent.mode != "interactive":
        return None

    doc_questions.turn_ended(db, agent)
    db.clear_permission_requests(agent_id, keep_terminal=True)
    try:
        tasks.sweep(db)
    except Exception:  # noqa: BLE001 -- keep the rest of turn end running
        log.exception("brindle: queued-task sweep failed")
    try:
        supervisor_state.refresh(db, agent_id)
    except Exception:  # noqa: BLE001 -- keep the rest of turn end running
        log.exception("brindle: supervisor state update failed")

    # The inbox already gives the runner another turn. Waiting until it is
    # drained also avoids spending a reminder while an earlier nudge is queued.
    if db.pending_count(agent_id):
        return None
    decision = autopilot.on_stop(db, agent, {})
    if decision and decision.get("decision") == "block":
        reason = decision["reason"]
        db.enqueue(agent_id, reason, None)
        return reason
    return None


# -- system prompt -----------------------------------------------------------


NATIVE_SUPERVISOR_NOTE = (
    "You are the brindle supervisor for this session. The person reads your replies directly "
    "in this chat. Use the brindle supervisor tools to delegate and manage work. When you "
    "need to wait for a worker, end your turn. Worker results arrive as new messages. "
    "Give the person your summary in this chat without calling report_result. "
    "Don't narrate hand-offs: assigning a task, starting a worker or requesting a review needs no "
    "words, and brindle's notes and workers' messages need no acknowledgement. Speak only when you "
    "have a result or a question for the person."
)


def system_prompt(profile_prompt: str) -> str:
    """The loop's system prompt for a supervisor: the profile's prompt as
    agents._profile_for composed it (supervisor rules, autopilot guide, code
    map, other sessions), NATIVE_SUPERVISOR_NOTE (in place of the worker's
    runner.NATIVE_NOTE) and providers.DELIVERY_NOTE."""
    return "\n\n".join(filter(None, [profile_prompt, NATIVE_SUPERVISOR_NOTE, DELIVERY_NOTE]))


# -- permissions -------------------------------------------------------------


def supervisor_permissions(mode: str | None, allowed: list[str] | None,
                           brindle_tools: Iterable[str]) -> Permissions:
    """Permissions for a native supervisor: every tool in ``brindle_tools``
    (what SupervisorTools listed: the server applies its own refusals)
    allowed; anything else by ``mode`` (the profile's, else
    config.claude_permission_mode()) and ``allowed``. Only the decision the
    profile leaves: the loop asks the shared policy first, and its deny or ask
    stands for brindle's tools too (runner.permission_decision)."""
    from brindle.config import claude_permission_mode

    return Permissions(mode or claude_permission_mode(), allowed, tools=brindle_tools)


# -- launch ------------------------------------------------------------------


# The agent mark holding the routing session start validated for a native
# supervisor (ROUTING_FIELDS as JSON): every later step reads it, never the
# profile file or the owner's settings again, so an edit or deletion between
# preflight and launch changes nothing.
CHOICE_MARK = "native-supervisor-route"
# What is recorded: where the model is and the name of its key's variable.
# Never a credential value: the key is read from the keystore or environment
# when the pane starts (credential_names).
ROUTING_FIELDS = ("name", "provider", "model", "effort", "api", "base_url", "region", "project",
                  "api_key_env", "local", "context_tokens")


def record_choice(db: DB, agent_id: str, route: Profile) -> None:
    """Record ``route``'s ROUTING_FIELDS on supervisor ``agent_id``'s row
    before its launch, deferred or not. ``route`` is the *effective* route:
    agents._profile_for's whole composition (the owner's choice, kind
    overrides, managed models, newest and default model) worked out once at
    session start, then validated (supervisor_problem)."""
    db.set_mark(agent_id, CHOICE_MARK, json.dumps(_route_fields(route)))


def _route_fields(route: Any) -> dict[str, Any]:
    return {f: getattr(route, f) for f in ROUTING_FIELDS}


def _on_route(live: Profile, fields: Mapping[str, Any]) -> Profile:
    from dataclasses import replace

    return replace(live, **{f: fields[f] for f in ROUTING_FIELDS if f in fields})


def _recorded(db: DB | None, agent: Any) -> dict[str, Any] | None:
    """The routing fields ``agent`` runs on: the route held in memory on an
    unsaved agent (session start, before its row exists), else the one
    recorded on its row; None for any other agent."""
    held = getattr(agent, "_native_route", None)
    if held is not None:
        return _route_fields(held)
    if not is_native_supervisor(agent):
        return None
    if db is not None:
        raw = db.mark(agent.id, CHOICE_MARK)
    else:
        own = DB()
        try:
            raw = own.mark(agent.id, CHOICE_MARK)
        finally:
            own.conn.close()
    if not raw:
        return None
    try:
        fields = json.loads(raw)
    except ValueError:
        return None
    return fields if isinstance(fields, dict) else None


def recorded_route(db: DB, agent: Any, live: Profile) -> Profile | None:
    """``live`` on ``agent``'s recorded (or held) route, None when it has none:
    agents._profile_for's test for its recorded-route branch."""
    fields = _recorded(db, agent)
    return _on_route(live, fields) if fields is not None else None


def chosen_profile(db: DB, agent_id: str, live: Profile) -> Profile:
    """``live`` (the supervisor profile with its prompt, rules and guide
    composed now) on the routing recorded for ``agent_id``, or ``live``
    unchanged when none was recorded (a CLI supervisor). Reads no profile file.
    agents._profile_for's recorded-route branch: for such an agent it skips
    every live routing step and its early refusals (_with_supervisor_choice,
    the routing fields of the kind overrides, managed apply_profile and
    refusal, the review launch's model, newest and default model), takes this,
    then route_refusal."""
    agent = db.get_agent(agent_id)
    if agent is None:
        return live
    return recorded_route(db, agent, live) or live


def route_refusal(route: Profile, repo_root: str, m: Any) -> str | None:
    """Why the org's current policy won't run the recorded ``route``, or None:
    judged on the route's own provider and model, never on what its profile's
    name resolves to now (RoutingPolicy.refusal reads that: an edited file
    could authorize another model, a deleted one refuse a good route). The
    routing policy's checks (provider, allowed models, allowed profiles), then
    managed models under ``m`` (managed_models.refusal), and, as apply_profile
    is skipped, a native model the managed config no longer lists. Refused
    means the launch fails (AgentError); a route is never swapped."""
    from brindle.pro import managed_models
    from brindle.service.routing import RoutingPolicy

    if why := RoutingPolicy.load(repo_root).policy_refusal(route, route.provider, route.model):
        return why
    if m is None:
        return None
    if why := managed_models.refusal(m, route):
        return f"managed models: {why}"
    c = getattr(m, "config", None)
    if (route.provider == "native" and getattr(m, "setup", None) is None and c is not None
            and c.model_ids and route.model not in c.model_ids):
        return (f"managed models: org {m.org_id} no longer lists {route.model!r} among its models "
                f"({', '.join(c.model_ids)}); start a new session on one it lists")
    return None


def launch_credentials(agent: Any, ws: Any, route: Profile, m: Any) -> dict[str, str]:
    """The credential values the pane of ``agent`` (unsaved at preflight)
    on ``route`` will get, from the pane's own calculation
    (agents._effective_window_env, under workspace ``ws`` and managed models
    ``m``): inherited tmux environment, stored keys, pane_auth's deny rules
    and an org's deny_personal_keys, the org's key set after that denial, and
    the final scrub. Only ``credential_names``' values, held in memory for
    preflight, never written anywhere."""
    from brindle import agents

    agent._native_route = route
    agent._pane_environment = None      # worked out for this route, not a cached one
    env = agents._effective_window_env(agent, ws, m)
    return {n: env[n] for n in credential_names(agent, ws.repo_root) if env.get(n)}


def credential_names(agent: Any, repo_root: str | None, db: DB | None = None) -> frozenset[str]:
    """The credential names ``agent``'s pane may get (stored keys included,
    through keystore.pane_keys): for a native supervisor, its route's
    ``api_key_env`` and cloud ``api`` (the one preflight holds in memory on
    the unsaved agent, else the recorded one) through
    secrets.provider_credentials, where secrets.agent_credentials reads only
    the base profile's. Everyone else: agent_credentials as today.
    agents._window_environment calls this in its place, so the deny and scrub
    rules after it still apply."""
    from brindle import secrets

    fields = _recorded(db, agent) if agent.provider == "native" else None
    if fields is not None:
        return secrets.provider_credentials(agent.provider, fields.get("api_key_env"),
                                            api=fields.get("api"))
    return secrets.agent_credentials(agent.provider, agent.profile, repo_root)


def supervisor_profile(profile: Profile, choice: Profile) -> Profile:
    """The supervisor profile running on ``choice``, a native profile the
    owner picked (agents.supervisor_choice): its endpoint whole (base_url,
    api, api_key_env, region, project, local, context_tokens) as well as
    provider, model and effort, which is all agents._with_supervisor_choice
    copies today. Session preflight and the launch both take this one
    profile, so what was checked is what runs."""
    from dataclasses import replace

    # The chosen profile's name too: the org's allowed profiles judge the choice.
    return replace(profile, name=choice.name, provider=choice.provider, model=choice.model,
                   effort=choice.effort or profile.effort, api=choice.api, base_url=choice.base_url,
                   api_key_env=choice.api_key_env, region=choice.region, project=choice.project,
                   local=choice.local, context_tokens=choice.context_tokens)


def supervisor_problem(profile: Profile, credentials: Mapping[str, str]) -> str | None:
    """Why ``profile`` can't lead a session on the native loop, or None: not
    a native profile, no usable endpoint (runner.endpoint_for's checks: an API
    key, a keyless local server, or a Bedrock/Vertex route on the machine's
    cloud sign-in all qualify), or a subscription login
    (profiles.subscription_token_problem): those stay in their vendors' CLIs.
    The key is looked for in ``credentials`` (launch_credentials), not this
    process's environment, so a key that only the store holds passes and a
    denied one fails."""
    from dataclasses import replace

    from brindle.native import runner
    from brindle.native.client import CLOUD_APIS
    from brindle.profiles import subscription_token_problem

    if profile.provider != "native":
        return f"profile {profile.name!r} runs {profile.provider}, not brindle's own loop"
    if problem := subscription_token_problem(profile):
        return problem    # a subscription leads in its vendor's CLI
    api = (profile.api or "openai").lower()
    try:
        # The endpoint's own checks; its key is looked for below, among the launch's.
        runner.endpoint_for(profile if api in CLOUD_APIS else replace(profile, api_key_env=None))
    except ValueError as e:
        return str(e)
    if api not in CLOUD_APIS and profile.api_key_env and not credentials.get(profile.api_key_env):
        return (f"profile {profile.name!r} needs the {profile.api_key_env} key, which this session's "
                "launch wouldn't get: store it with `brindle keys` or set it in your environment")
    return None


def run_supervisor(db: DB, agent_id: str, resume: str | None = None, *,
                   poll: float = 0.5, exit_when_idle: bool = False) -> int:
    """The runner for a native supervisor (runner.run_native hands an
    interactive agent here): the loop with SupervisorTools, system_prompt and
    supervisor_permissions, one turn per take_turn_input, end_turn after each.
    Same return codes as run_native."""
    from brindle.native import runner

    if not is_native_supervisor(db.get_agent(agent_id)):
        raise ValueError(f"agent {agent_id} isn't a native supervisor")
    return runner.run_native(db, agent_id, resume, poll=poll, exit_when_idle=exit_when_idle)
