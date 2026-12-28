"""The turn loop: ask the model, run its tool calls, repeat until it stops.

``NativeAgent.run(prompt)`` is one turn in brindle's sense (what a pasted
message starts in a wrapped CLI): the model works until it replies without
tool calls. Between model calls the loop drains ``inbox`` (messages queued
for the worker while it worked) and reports ``on_status``, so the provider
knows the worker's state without hooks or a screen to read.

Context is kept under ``LoopConfig.context_tokens`` (estimated at four
characters a token) in two steps: old tool results are trimmed first, and
if that isn't enough the middle of the conversation is folded into a
summary of what was done, keeping the task and the latest turns verbatim.
The summary is written by the model (one extra call, without tools); if
that call fails, comes back empty or asks for tools, a deterministic
summary built by brindle stands in.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field, replace
from pathlib import Path
from threading import Event
from time import monotonic
from typing import Callable

from brindle.native import asks
from brindle.native.client import Client, ClientError, CredentialError, Reply, ToolCall, Usage
from brindle.native.events import EventLog, _last_seq, mask_interrupted_tail
from brindle.native.permissions import Permissions
from brindle.native.route import origin
from brindle.native.tools import Toolbox, ToolResult
from brindle.redact import mask_data

DELIVERY_PREFIX = "brindle delivered this message"
MAX_SUMMARY_LINES = 150
# What a call the person's Stop cut short returns to the model.
STOPPED = "Stopped by the person before it finished. Wait for their next message."
SUMMARY_SYSTEM = ("You are summarizing your own work so far so you can continue it later with less context. "
                  "Write terse notes for yourself: files changed, commands run and their results, and "
                  "what remains to be done. Do not call tools.")


@dataclass(frozen=True)
class InboxInput:
    id: int
    text: str
    prefix: str = ""
    # Who sent it, for the drawn view: "person", "brindle", or "<profile> agent <id>".
    sender: str | None = None
    display_content: str | None = None
    # A lead's message from one of its workers: who, on which branch, how long it had worked (supervisor._credit).
    worker: dict | None = None


@dataclass
class LoopConfig:
    context_tokens: int = 32_000    # the model's window, less headroom for its reply
    keep_recent: int = 12           # messages kept verbatim when folding
    old_result_chars: int = 400     # how much of an old tool result survives trimming
    max_steps: int = 200            # model calls per run(); a runaway loop's ceiling
    continue_on_length: int = 2     # nudges after a reply cut off at max_tokens


@dataclass
class Step:
    reply: Reply
    results: list[tuple[ToolCall, ToolResult]] = field(default_factory=list)


class NativeAgent:
    def __init__(self, client: Client, toolbox: Toolbox, permissions: Permissions,
                 system_prompt: str, *, config: LoopConfig | None = None,
                 transcript: Path | str | None = None,
                 on_status: Callable[[str], None] | None = None,
                 inbox: Callable[[], list[InboxInput]] | None = None,
                 ask: Callable[[str, dict], bool] | None = None,
                 policy: Callable[[str, dict], str | None] | None = None,
                 log: Callable[[str], None] | None = None,
                 on_text: Callable[[str], None] | None = None,
                 app: Callable[[str, str, dict, bool], asks.Pending | None] | None = None,
                 allowed: Callable[[], list[str]] | None = None,
                 prompt_budget: Callable[[], int] | None = None,
                 agent_id: str | None = None):
        self.client = client
        self.toolbox = toolbox
        self.permissions = permissions
        self.system_prompt = system_prompt
        self.config = config or LoopConfig()
        self._prompt_budget = prompt_budget
        self.transcript = Path(transcript) if transcript else None
        # The transcript's events (brindle.native.events): what the app follows live.
        self.events = EventLog(self.transcript) if self.transcript else None
        self._agent_id = agent_id
        self._on_status = on_status or (lambda s: None)
        self._inbox = inbox or (lambda: [])
        self._ask = ask  # None: nobody to ask, so 'ask' means refuse
        # Opens a request in the app first (asks.open_request): its id, the tool and arguments,
        # and whether a pattern allowed for it could take effect (not where the shared policy
        # asked). None, or None from it: no app to ask, straight to ``ask``.
        self._app = app
        self._allowed = allowed  # the patterns kept by allow_pattern (asks.allowed), read again after one
        self._policy = policy  # The runner owns identity and shared policy; CLI helpers do not.
        self._log = log or (lambda s: None)
        self._on_text = on_text  # streamed text deltas of the model's replies
        self.messages: list[dict] = []
        self.pending_message_id: int | None = None
        self.input_ids: list[int] = []
        self.usage = Usage()
        self.model: str | None = None
        self.steps = 0
        self.folded = 0  # how many messages the summary stands for
        self._summary_lines: list[str] = []

    # -- one turn ------------------------------------------------------------

    def run(self, prompt: str, *, message_id: int | None = None, prefix: str = "",
            sender: str | None = None, display_content: str | None = None,
            worker: dict | None = None, on_started: Callable[[], None] | None = None) -> str:
        """Work on ``prompt`` until the model answers without tool calls;
        that answer is returned. Raises ClientError if the endpoint fails
        for good. ``prefix``: the line that says who sent queued message
        ``message_id`` (a supervisor's turn input), kept with it for recovery.
        ``sender``: who that was, recorded on turn_start (InboxInput.sender);
        ``worker``: the worker it is from, for a lead (InboxInput.worker).
        ``on_started`` runs after recording the input and before calling the model."""
        cutoffs = 0
        start, reason = self.steps, "error"
        # Whether this turn's turn_start is written: only an opened turn is closed (a turn_end with
        # no turn_start of its own would close the turn before it). The setup is inside the try,
        # so the person's Stop arriving during it still leaves the agent idle; one arriving just
        # after the start is written, before ``opened`` is, is settled by what the log holds.
        opened = False
        before = len(self.messages)
        written = self.events.seq if self.events is not None else 0
        streamed: list[str] = []
        before_assistant: tuple[int, int] | None = None

        def stream(delta: str) -> None:
            streamed.append(delta)
            self._stream(delta)

        try:
            self._on_status("processing")
            if message_id is not None and message_id == self.pending_message_id:
                # The checkpoint already contains the prompt and any tool results: this goes on
                # with the stopped turn (``resumed``), so the view draws its message once.
                self._record("turn_start", content=prompt, resumed=True)
                self.pending_message_id = None
            else:
                self.input_ids.clear()
                source = (InboxInput(message_id, prompt, prefix, sender, display_content, worker)
                          if message_id is not None else None)
                self._user(prefix + prompt, "turn_start", source=source)
            opened = True
            if on_started is not None:
                on_started()
            for _ in range(self.config.max_steps):
                self._drain_inbox()
                self._fit_context()
                extra = {"on_text": stream} if self._on_text else {}
                if self.events is not None:
                    extra["on_backoff"] = self._backoff
                reply = self.client.complete(self.system_prompt, self.messages, self.toolbox.specs(), **extra)
                self.steps += 1
                self.usage = self.usage + reply.usage
                self.model = reply.model or self.model
                before_assistant = (self.events.seq if self.events is not None else 0, len(self.messages))
                self._assistant(reply)
                streamed.clear()
                before_assistant = None
                if reply.tool_calls:
                    for call in reply.tool_calls:
                        self._record("tool_call", id=call.id, name=call.name, arguments=call.arguments)
                        self._tool(call, self._execute(call))
                    continue
                if reply.stop_reason == "length" and cutoffs < self.config.continue_on_length:
                    cutoffs += 1
                    self._user("Your reply was cut off by the output limit. Continue from where it stopped.", "nudge")
                    continue
                if reply.truncated_call and cutoffs < self.config.continue_on_length:
                    cutoffs += 1
                    self._user("Your last tool call didn't come through: the reply ended at an unfinished "
                               "<tool_call>. Make the call again, as a proper tool call.", "nudge")
                    continue
                reason = "done"
                return reply.text
            reason = "max_steps"
            self._record("note", kind="max_steps", text=f"stopped after {self.config.max_steps} model calls")
            last = self.messages[-1]
            return (last.get("content") or "") if last["role"] == "assistant" else ""
        except KeyboardInterrupt:
            # The person's Stop (the runner raises it for the pane's Ctrl-C): the
            # request or call in flight is abandoned, and every call the model
            # asked for gets an answer, so the conversation goes on from here.
            reason = "stopped"
            opened = opened or self._recorded_since(written, before)
            if opened:
                if before_assistant is not None and self._recorded_since(*before_assistant):
                    streamed.clear()
                self._close_calls(STOPPED)
                partial = mask_interrupted_tail("".join(streamed)) if streamed else ""
                if partial.strip():
                    self.messages.append({"role": "assistant", "content": partial, "tool_calls": []})
                    self._record("assistant", content=partial, stop_reason="stopped", tool_calls=[])
                else:
                    self._record("note", kind="stopped", text="Stopped by the person.")
            raise
        except Exception as e:
            if opened:
                details = {}
                if isinstance(e, CredentialError):
                    details["credential"] = e.credential
                    if e.key_env:
                        details["key_env"] = e.key_env
                self._record("error", kind=type(e).__name__, message=str(e), **details)
            raise
        finally:
            if opened:
                self._record("turn_end", reason=reason, steps=self.steps - start)
            self._on_status("idle")

    def _recorded_since(self, written: int, before: int) -> bool:
        """Reconcile a turn start or reply interrupted between history and the log.

        The last complete line decides whether the message was recorded and
        resets the writer's sequence. Drop a history entry the log never got.
        With no log, the conversation decides.
        """
        if self.events is None:
            return len(self.messages) > before
        last = _last_seq(self.events.path)
        self.events.seq = self.events.deltas.after = last
        if last > written:
            return True
        del self.messages[before:]
        return False

    def _backoff(self, attempt: int, of: int, wait_seconds: int, reason: str) -> bool:
        channel = None
        request_id = None
        deadline = monotonic() + wait_seconds
        if self._agent_id is not None:
            from brindle.daemon.holds import RESEND_PREFIX

            candidate = RESEND_PREFIX + uuid.uuid4().hex
            channel = asks.HoldChannel(self._agent_id, candidate, candidate, keepable=False)
            if channel.register(wait_seconds):
                request_id = candidate
            else:
                channel = None
        try:
            self._record("backoff", attempt=attempt, of=of, wait_seconds=wait_seconds,
                         reason=reason, id=request_id)
            if channel is None:
                return False
            while (left := deadline - monotonic()) > 0:
                held, answer = channel.wait(min(left, asks.WAIT_STEP))
                if answer == "resend":
                    return True
                if not held:
                    # Losing the daemon leaves the original backoff deadline in force.
                    Event().wait(max(0, deadline - monotonic()))
                    break
            return True
        finally:
            if channel is not None:
                channel.end()

    def _stream(self, delta: str) -> None:
        """A streamed text delta: to the sidecar the app follows, then to ``on_text``."""
        if self.events is not None:
            try:
                self.events.deltas.write(delta)
            except OSError:
                pass    # the live view is an extra: never stops the reply
        self._on_text(delta)

    def _execute(self, call: ToolCall) -> ToolResult:
        if call.parse_error:
            return ToolResult(call.parse_error, True)
        if call.name not in self.toolbox.tools:
            return self.toolbox.call(call.name, call.arguments)  # the "unknown tool" error
        verdict = self._policy(call.name, call.arguments) if self._policy is not None else None
        # The shared policy's own verdict stands every time: a pattern kept for the
        # profile (Permissions) is never read for this call, so none may be kept for it.
        keepable = verdict is None
        if verdict is None:
            verdict = self.permissions.decide(call.name, call.arguments)
        if verdict == "ask":
            verdict = self._ask_app(call, keepable)
        if verdict == "ask":
            if self._ask is not None:
                self._on_status("waiting")
                try:
                    verdict = "allow" if self._ask(call.name, call.arguments) else "deny"
                finally:
                    self._on_status("processing")
            else:
                verdict = "deny"
        if verdict == "deny":
            what = call.arguments.get("command") or call.arguments.get("path") or ""
            why = self.permissions.reason(call.name, call.arguments)
            return ToolResult(f"{call.name} {what!s} is not permitted by this worker's permissions"
                              + (f": {why}" if why else " (permission_mode and allowed_tools)")
                              + ". Run allowed commands one at a time, use another approach, or report "
                              "that the task needs it.", True)
        self._log(f"{call.name} {_brief(call.arguments)}")
        return self.toolbox.call(call.name, call.arguments)

    def _ask_app(self, call: ToolCall, keepable: bool = True) -> str:
        """Record the request (``permission_request``) and, while the app can
        answer it (brindle.native.asks), wait for that answer: 'allow',
        'deny', or 'ask' when none came, for the old way (``ask``). The hold
        is opened before the event is written, so an answer sent as soon as
        the app shows it has somewhere to go. ``keepable``: whether the app
        may offer allow_pattern (``keepable`` on the event)."""
        request_id = uuid.uuid4().hex[:16]
        pending = self._app(request_id, call.name, call.arguments, keepable) if self._app is not None else None
        self._record("permission_request", id=request_id, tool=call.name, **asks.fields(call.name, call.arguments),
                     tool_call_id=call.id, name=call.name, arguments=call.arguments, keepable=keepable,
                     via="app" if pending else "inbox")
        if pending is None:
            return "ask"
        self._on_status("waiting")
        try:
            answer = pending.wait()
        finally:
            self._on_status("processing")
        if answer == "allow_pattern" and self._allowed is not None:
            self.permissions.add(self._allowed())    # the pattern the route kept, for the calls after this one
        self._record("note", kind="permission_answer", text=f"{request_id}: {answer or 'no answer in the app'}")
        if answer in ("allow_once", "allow_pattern"):
            return "allow"
        return "deny" if answer == "deny" else "ask"

    # -- messages ------------------------------------------------------------

    def _user(self, text: str, kind: str, *, source: InboxInput | None = None) -> None:
        """A user message: the turn's prompt (``turn_start``), or one that
        came mid-turn (a ``note`` of ``kind``: a delivered message, a nudge)."""
        message: dict = {"role": "user", "content": text}
        if source is not None:
            self.input_ids.append(source.id)
            message["inbox"] = (source.id, source.prefix)
        self.messages.append(message)
        view = {}
        if source is not None and source.sender is not None:
            view["sender"] = source.sender
            if source.display_content is not None:
                view["display_content"] = source.display_content
            elif kind == "message":
                view["display_content"] = source.text
            if source.worker is not None:
                view["worker"] = source.worker
        if kind == "turn_start":
            self._record("turn_start", content=source.text if source else text, **view)
        else:
            self._record("note", kind=kind, text=text, **view)

    def _assistant(self, reply: Reply) -> None:
        message = {"role": "assistant", "content": reply.text, "tool_calls": reply.tool_calls}
        if reply.raw is not None:   # the reply's own blocks, sent back as they came (see Reply.raw)
            message["raw"] = reply.raw
        self.messages.append(message)
        # ``message`` has the shape brindle.usage reads from Claude Code's own
        # transcripts, so a native worker's usage shows up like any other.
        self._record("assistant", content=reply.text, stop_reason=reply.stop_reason,
                     tool_calls=[{"id": c.id, "name": c.name, "arguments": c.arguments} for c in reply.tool_calls],
                     message={"id": f"native-{self.steps}", "model": reply.model, "usage": {
                         "input_tokens": reply.usage.input_tokens, "output_tokens": reply.usage.output_tokens,
                         "cache_read_input_tokens": reply.usage.cache_read_tokens}})
        self._record_usage(reply, "reply")

    def _record_usage(self, reply: Reply, kind: str) -> None:
        u, total = reply.usage, self.usage
        # Where the request went: the client's endpoint after the call, which a refusal can have
        # switched to a local model. The header's route and cost read it (view._native_meter).
        # Only its origin (scheme, host, port) is kept: a custom endpoint's path or query can hold a key.
        endpoint = getattr(self.client, "endpoint", None)
        where = ({"route": {"api": endpoint.api, "origin": origin(endpoint.base_url), "region": endpoint.region}}
                 if endpoint is not None else {})
        self._record("usage", kind=kind, model=reply.model, input_tokens=u.input_tokens,
                     output_tokens=u.output_tokens, cache_read_tokens=u.cache_read_tokens,
                     total={"input_tokens": total.input_tokens, "output_tokens": total.output_tokens,
                            "cache_read_tokens": total.cache_read_tokens}, **where)

    def _tool(self, call: ToolCall, result: ToolResult) -> None:
        self.messages.append({"role": "tool", "tool_call_id": call.id, "name": call.name,
                              "content": result.content, "is_error": result.is_error})
        self._record("tool_result", tool_call_id=call.id, name=call.name,
                     content=result.content, is_error=result.is_error)

    def _close_calls(self, text: str) -> None:
        """Answer, with ``text``, each call of the last reply that has no result
        yet: a reply's calls must all be answered before the model is asked again."""
        at = next((i for i in range(len(self.messages) - 1, -1, -1) if self.messages[i]["role"] == "assistant"), None)
        if at is None:
            return
        answered = {m.get("tool_call_id") for m in self.messages[at + 1:] if m["role"] == "tool"}
        for call in self.messages[at].get("tool_calls") or []:
            if call.id not in answered:
                self._tool(call, ToolResult(text, True))

    def _drain_inbox(self) -> None:
        for source in self._inbox():
            text = source.prefix + source.text
            if not text.startswith(DELIVERY_PREFIX):
                # The model's generic delivery line; who sent it stays for the drawn view.
                source = replace(source, prefix=f"{DELIVERY_PREFIX}:\n\n")
                text = source.prefix + source.text
            self._user(text, "message", source=source)

    def _record(self, type_: str, **fields) -> None:
        if self.events is not None:
            self.events.record(type_, **fields)   # a masked copy; the live call is unchanged

    # -- saving the conversation (so a paused worker resumes where it was) ---

    def _saved_state(self, *, in_flight: bool = False) -> dict:
        messages = [_to_json(m) for m in self.messages]
        active = set(self.input_ids) if in_flight else set()
        for message in messages:
            if "inbox" in message and message["inbox"][0] not in active:
                message.pop("inbox", None)
        return {
            "messages": mask_data(messages),
            "summary_lines": mask_data(self._summary_lines), "folded": self.folded, "steps": self.steps,
            "usage": [self.usage.input_tokens, self.usage.output_tokens, self.usage.cache_read_tokens],
            "model": self.model,
        }

    def checkpoint(self, message_id: int | None = None) -> str:
        """Keep masked history, with inbox references for an unfinished request."""
        data = self._saved_state(in_flight=message_id is not None)
        if message_id is not None:
            data.update(pending_message_id=message_id, input_ids=self.input_ids)
        return json.dumps(data)

    def save(self, path: Path | str) -> None:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(self.checkpoint(), encoding="utf-8")
        tmp.replace(path)

    def load(self, path: Path | str) -> bool:
        """Restore a saved conversation; False (and nothing changed) if
        ``path`` is missing or unreadable."""
        try:
            return self._load(json.loads(Path(path).read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            return False

    def restore_checkpoint(self, checkpoint: str, inbox_body: Callable[[int], str | None]) -> bool:
        try:
            data = json.loads(checkpoint)
            if "pending_message_id" not in data and "input_ids" not in data:
                return self._load(data)
            message_id = data["pending_message_id"]
            input_ids = data["input_ids"]
            if type(message_id) is not int or not input_ids or input_ids[0] != message_id:
                return False
            restored = []
            for message in data["messages"]:
                if "inbox" in message:
                    mid, prefix = message["inbox"]
                    if message["role"] != "user" or mid not in input_ids:
                        return False
                    body = inbox_body(mid)
                    if body is None:
                        return False
                    message["content"] = prefix + body
                    message["inbox"] = (mid, prefix)
                    restored.append(mid)
            if restored != input_ids:
                return False
            self._load(data)
        except (ValueError, KeyError, TypeError):
            return False
        self.pending_message_id = message_id
        self.input_ids = input_ids
        return True

    def _load(self, data: dict) -> bool:
        messages = [_from_json(m) for m in data["messages"]]
        self.messages = messages
        self.pending_message_id = None
        self.input_ids.clear()
        self._summary_lines = list(data.get("summary_lines") or [])
        self.folded = int(data.get("folded") or 0)
        self.steps = int(data.get("steps") or 0)
        u = data.get("usage") or [0, 0, 0]
        self.usage = Usage(*[int(x) for x in u])
        self.model = data.get("model")
        return True

    # -- context -------------------------------------------------------------

    def estimated_tokens(self) -> int:
        return (len(self.system_prompt) + sum(_size(m) for m in self.messages)) // 4

    def _fit_context(self) -> None:
        budget = self._prompt_budget() if self._prompt_budget is not None else self.config.context_tokens
        if self.estimated_tokens() <= budget:
            return
        # 1. Old tool results are the bulk, and the model has acted on them.
        keep_from = max(0, len(self.messages) - self.config.keep_recent)
        for m in self.messages[:keep_from]:
            if m["role"] == "tool" and len(m["content"]) > self.config.old_result_chars:
                m["content"] = m["content"][:self.config.old_result_chars] + "\n[trimmed]"
        if self.estimated_tokens() <= budget:
            return
        # 2. Fold the middle into a summary: the task (first user message)
        #    and the recent messages stay as they are. A summary already
        #    there (an earlier fold) is extended, not summarized again.
        start = 3 if len(self.messages) > 2 and self.messages[1].get("summary") else 1
        if keep_from <= start:
            return
        # Fold complete exchanges, including the results of calls at the boundary.
        while keep_from < len(self.messages) and self.messages[keep_from]["role"] == "tool":
            keep_from += 1
        # Keep active inbox inputs verbatim and in order while compacting work
        # around them. The credential checkpoint still needs their references.
        active_ids = set(self.input_ids)
        retained = []
        folded = []
        for message in self.messages[start:keep_from]:
            if "inbox" in message and message["inbox"][0] in active_ids:
                retained.append(message)
            else:
                folded.append(message)
        if not folded:
            return
        self.folded += len(folded)
        lines = self._model_summary(self.messages[:start], folded)
        by = "the model"
        if lines is None:
            lines, by = self._summarize(folded), "brindle"
        self._summary_lines += lines
        self._summary_lines = self._summary_lines[-MAX_SUMMARY_LINES:]
        summary = "\n".join([
            "[Earlier work in this session, summarized by brindle to save context]",
            *self._summary_lines,
            "[End of summary. Files you changed are still changed on disk; re-read anything you need exactly.]",
        ])
        self.messages[1:keep_from] = [
            {"role": "user", "content": summary, "summary": True},
            {"role": "assistant", "content": "Understood; continuing from that state.", "tool_calls": []},
            *retained,
        ]
        self._record("note", kind="fold", text=f"context folded: {len(folded)} messages summarized by {by}")

    def _model_summary(self, head: list[dict], folded: list[dict]) -> list[str] | None:
        """Ask the model to summarize ``folded``; None if it can't (endpoint
        error, empty reply, tool calls), so the caller falls back."""
        # ``head`` (the task, and an earlier summary) gives the model its
        # bearings. A trailing assistant turn loses its tool calls, whose
        # results are in the kept messages, and leading results lose their calls.
        body = list(folded)
        while body and body[0]["role"] == "tool":
            body.pop(0)
        if body and body[-1]["role"] == "assistant" and body[-1].get("tool_calls"):
            body[-1] = {**body[-1], "tool_calls": []}
        if body and body[-1]["role"] == "tool":
            body.append({"role": "assistant", "content": "(continuing)", "tool_calls": []})
        ask = {"role": "user", "content": "Summarize the work done in the messages above, as a short list "
                                          "of lines: files changed, commands run and their results, what "
                                          "remains. Reply with the summary only."}
        try:
            extra = {"on_backoff": self._backoff} if self.events is not None else {}
            reply = self.client.complete(SUMMARY_SYSTEM, head + body + [ask], [], **extra)
        except (ClientError, OSError):
            return None
        self.usage = self.usage + reply.usage
        self._record_usage(reply, "summary")
        if reply.tool_calls:
            return None
        lines = [ln.rstrip() for ln in (reply.text or "").splitlines() if ln.strip()]
        return lines or None

    @staticmethod
    def _summarize(messages: list[dict]) -> list[str]:
        lines = []
        for m in messages:
            if m["role"] == "assistant":
                if m.get("content"):
                    lines.append(f"- you said: {_short(m['content'], 300)}")
                for c in m.get("tool_calls") or []:
                    lines.append(f"- you ran {c.name} {_brief(c.arguments)}")
            elif m["role"] == "tool":
                status = "error" if m.get("is_error") else "ok"
                lines.append(f"  -> {status}: {_short(m['content'], 160)}")
            elif m["role"] == "user":
                lines.append(f"- message: {_short(m['content'], 300)}")
        return lines

def _to_json(m: dict) -> dict:
    out = dict(m)
    if "tool_calls" in out:
        out["tool_calls"] = [{"id": c.id, "name": c.name, "arguments": c.arguments} for c in out["tool_calls"]]
    return out


def _from_json(m: dict) -> dict:
    from brindle.native import cloud

    out = dict(m)
    if "tool_calls" in out:   # a malformed entry raises here, and load refuses the save
        out["tool_calls"] = [ToolCall(c["id"], c["name"], c.get("arguments") or {}) for c in out["tool_calls"]]
    if legacy := cloud.legacy_gemini_raw(m):   # a save from before Reply.raw: its signed calls as Gemini parts
        out["raw"] = legacy
    return out


def _size(m: dict) -> int:
    n = len(m.get("content") or "")
    for c in m.get("tool_calls") or []:
        n += len(c.name) + len(json.dumps(c.arguments))
    return n


def _short(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[:limit - 3] + "..."


def _brief(args: dict) -> str:
    for key in ("command", "path", "pattern"):
        if key in args:
            return _short(str(args[key]), 120)
    return _short(json.dumps(args), 120)
