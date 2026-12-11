/* The native event stream (events.ts) folded into turns: what was asked, and
   everything done about it in order: what the agent said, its runs of tool
   calls, messages that arrived mid-turn, and how it ended. `reduce` takes one
   event at a time, so a replay and a live follow build the same thing; it
   copies only the turn an event touches. */

import type { NativeDelta, NativeEvent, WorkerRef } from "./events";

/* Who sent a message: null for the person; else the agent (its profile) or "brindle". */
export interface Message {
  kind: "message";
  text: string;
  from: string | null;
  at: number;
  activity?: Notice | { kind: "report"; branch: string | null; summary: string } | ToldActivity;
  /* From one of a lead's workers: that worker, as brindle recorded it with the delivery. */
  credit?: Credit;
}

/* Team chat (s3, UC-65): a teammate's note to the session, delivered as information from a named remote
   sender (wake.remote_sender: `remote:<kind>:<handle>[.<tag>]`). `by` is the handle ("maya", or
   "maya.cache" for her supervisor); `text` is what they wrote, without brindle's header line. */
export interface ToldActivity {
  kind: "told";
  by: string;
  text: string;
  /* person, supervisor, agent or slack: who sent it, as the sender id says. */
  sender: string;
}

/* A Told-by card: from the log (a told prompt) or given to Conversation (`told`). */
export interface Told {
  by: string;
  text: string;
  at: number;
}

const REMOTE = /^remote:([a-z]+):([a-z0-9._-]+)$/;

/* The team chat header brindle puts above a teammate's text (wake.remote_body): "[team chat #search chat:…]". */
const REMOTE_HEAD = /^\[team chat(?: #[^\]\s]{1,80})?(?: chat:[0-9a-f]{1,64}(?::[0-9]{1,12}){1,2})?\]\n/;

/* A note from brindle (or another agent) as the view reads it: `text` is its one-line summary,
   `raw` what was delivered. What it is about, when the view can tell: a worker started (its
   profile and branch), or a review's verdict (the branch, and for changes, how many and the first). */
export interface Notice {
  kind: "notice";
  text: string;
  raw: string;
  about?: "started" | "review";
  who?: string;
  branch?: string | null;
  verdict?: "approved" | "changes";
  /* Approved, and brindle says it merged the branch. */
  merged?: boolean;
  changes?: number | null;
  finding?: string | null;
}

export interface Said {
  kind: "said";
  text: string;
  at: number;
  stopped: boolean;
}

export interface Step {
  id: string;
  name: string;
  args: Record<string, unknown>;
  start: number;
  end: number | null;
  result: { content: string; isError: boolean } | null;
  /* The call needed someone's yes (permission_request). */
  asked: boolean;
  /* That request as the event gave it: the id an answer names, and where it is held. */
  request: PermissionRequest | null;
}

export interface PermissionRequest {
  id: string | null;
  via: "app" | "inbox" | null;
  /* What the request shows: a command (Bash), else the path or glob. */
  command: string | null;
  pattern: string | null;
}

/* A run of tool calls with nothing said between them: one block. */
export interface Steps {
  kind: "steps";
  steps: Step[];
}

/* The loop's own word in a turn (it stopped at its step limit). */
export interface Note {
  kind: "note";
  text: string;
  at: number;
}

/* The turn failed (an `error` event): an endpoint that stopped answering, or the loop's own failure. */
export interface Failure {
  kind: "error";
  error: string;
  credential?: "aws" | "google" | "key";
  keyEnv?: string;
  message: string;
  at: number;
}

export type Item = Said | Steps | Message | Note | Failure;

export interface Turn {
  seq: number;
  /* What started it; null if the transcript begins mid-turn or Continue moved the prompt. */
  prompt: Message | null;
  /* Whether brindle or another agent started the turn, even if Continue moved its prompt. */
  startsBehind: boolean;
  items: Item[];
  start: number;
  end: number | null;
  reason: string | null;
  /* The context was summarised during this turn (a `fold` note). */
  summarised: { at: number; text: string } | null;
}

export interface Conversation {
  turns: Turn[];
  /* The last event's seq: the `since` to follow from. */
  seq: number;
  /* The reply being streamed now (deltas after `seq`), and the last delta read. */
  live: string;
  dseq: number;
  /* The model request brindle is about to send again (the last event was a `backoff`); any later
     event or streamed text means it went. */
  backoff?: Backoff | null;
}

export interface Backoff {
  id: string | null;
  attempt: number;
  of: number;
  wait: number;
  reason: string;
  at: number;
}

export const EMPTY: Conversation = { turns: [], seq: 0, live: "", dseq: 0, backoff: null };

/* A message as brindle delivers it: plain from the person, or from another
   agent wrapped by agents.format_message ("<details><summary>Message from
   <profile> agent <id></summary> ... </details>") and/or after the line
   agents.message_lead types ("brindle delivered this message from <profile> agent <id>:"). */
function parseMessage(raw: string, at: number, sender?: string, display = raw, worker?: WorkerRef): Message {
  const m = parseText(at, sender, display);
  if (!worker?.who || m.from === null) return m;
  return { ...m, credit: { who: worker.who, branch: worker.branch ?? null, seconds: worker.seconds ?? null } };
}

function parseText(at: number, sender: string | undefined, display: string): Message {
  let text = display.replace(/\r\n?/g, "\n").trim();
  if (sender === "person") return { kind: "message", text, from: null, at };
  const remote = sender ? REMOTE.exec(sender) : null;
  if (remote) {
    const said = display.replace(/\r\n?/g, "\n").replace(REMOTE_HEAD, "").trim();
    return { kind: "message", text: said, from: remote[2], at, activity: { kind: "told", by: remote[2], text: said, sender: remote[1] } };
  }
  let from = sender ?? null;
  const lead = /^brindle delivered this message(?: from (.+?))?:\s*\n?/.exec(text);
  if (lead && !sender) {
    from = lead[1] ?? "brindle";
    text = text.slice(lead[0].length).trim();
    if (from === "the person running brindle") return { kind: "message", text, from: null, at };
  }
  const wrapped = /^<details><summary>Message from (.+?)<\/summary>\s*([\s\S]*?)\s*<\/details>$/.exec(text);
  if (wrapped) {
    from ??= wrapped[1];
    text = wrapped[2].replace(/^Reply with the brindle send_message tool[^\n]*\n*/, "").trim();
  }
  // Older logs may only carry the inbox pointer or the notice's original text.
  const pointer = /^\[([^\]\n]+)\] (.*) \(full text: read_messages\(message_id=\d+\)\)$/.exec(text);
  if (pointer) {
    from ??= pointer[1].replace(/ ([0-9a-f]{8})$/i, " agent $1");
    text = pointer[2];
  }
  if (!from) {
    const report = /^([0-9a-f]{8}) reported on branch /i.exec(text);
    if (report) from = `agent ${report[1]}`;
    else if (/^(?:Started worker [0-9a-f]{8} \([^)]+\)|\[brindle(?: [^\]]+)?\] )/i.test(text)) from = "brindle";
  }
  if (!from) return { kind: "message", text, from, at };
  return { kind: "message", text, from: who(from), at, activity: activityOf(text, from, display) };
}

const who = (sender: string) => sender.replace(/(?:^| )agent \S+$/, "").trim() || "worker";

/* Text without brindle's delivery ids (a worker or task id, a workspace), for a line or a preview. */
export function tidy(text: string): string {
  return text
    .replace(/\s*\(workspace [0-9a-f-]+\)/gi, "")
    .replace(/(?<![\w/-])`?\b[0-9a-f]{8}(?:-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})?\b`?(?![\w/-]|\.[\w])/gi, "")
    .replace(/ {2,}/g, " ")
    .replace(/ +([.,:])/g, "$1")
    .trim();
}

function activityOf(text: string, sender: string, raw: string): NonNullable<Message["activity"]> {
  const details = /\n\s*<details><summary>Details<\/summary>\s*([\s\S]*?)\s*<\/details>$/.exec(text);
  const head = (details ? text.slice(0, details.index) : text).trim();
  const started = /^Started worker [\w-]+ \(([^)]+)\)(?: for task [\w-]+)?(?: in workspace [\w-]+)?(?: on branch (\S+?))?\.(?=\s|$)/.exec(head);
  if (started) {
    const [, profile, branch] = started;
    return { kind: "notice", text: `${profile} started${branch ? ` on ${branch}` : ""}`, raw, about: "started", who: profile, branch: branch ?? null };
  }
  const review = reviewOf(head);
  if (review) return { ...review, raw };
  const report = /^(?:Assigned task finished|[\w-]+ reported)(?: on branch `?([^`\s:]+)`?(?: \(workspace [^)]+\))?)?:\s*([\s\S]*)$/.exec(head);
  if (report && sender !== "brindle") {
    // What the worker wrote stays as written (a commit hash, an indented command); `tidy` is for a preview of it.
    return { kind: "report", branch: report[1] ?? null, summary: (details?.[1] || report[2]).trim() };
  }
  const system = sender === "brindle" || /^\[brindle(?: [^\]]+)?\]/i.test(head);
  const bodyText = tidy(head.replace(/^\[brindle(?: [^\]]+)?\]\s*/i, "")).replace(/`([^`]+)`/g, "$1").replace(/\s+/g, " ");
  return { kind: "notice", text: system ? bodyText || "Message from brindle" : `${who(sender)} · ${bodyText}`, raw };
}

/* A review's verdict, as brindle words it to a lead ("Review of <branch> (agent <id>): approved.",
   agents._review_text's "... at <sha>: CHANGES REQUESTED") or a worker's fix round
   (pipeline._send_back: "Review of your branch (round 1 of 3) requested changes:"). */
function reviewOf(head: string): Omit<Notice, "raw"> | null {
  const m = /^Review of (?:your branch|`?([^`\s:()]+)`?)(?: \([^)]*\))*(?: at [0-9a-f]+)?:?\s+(approved|changes requested|requested changes)\b[.:]?\s*([\s\S]*)$/i.exec(head);
  if (!m) return null;
  const branch = m[1] ?? null;
  if (/^approved$/i.test(m[2])) {
    const merged = /\bMerged\b/.test(m[3]);
    return { kind: "notice", text: merged ? "review approved, merged" : "review approved", about: "review", branch, verdict: "approved", merged };
  }
  const body = m[3].split(/\n\s*\n\s*Fix what's valid/)[0].trim();
  let changes: number | null = null;
  let finding: string | null = null;
  const counted = /^(\d+) findings?:\s*([\s\S]*)$/i.exec(body);
  const listed = [...body.matchAll(/^\s*(?:[-*•]|\d+[.)])\s+(.+)$/gm)].map((l) => l[1].trim());
  if (counted) [changes, finding] = [Number(counted[1]), counted[2].split("\n")[0].trim() || null];
  else if (listed.length) [changes, finding] = [listed.length, listed[0]];
  else finding = body.split("\n").find((l) => l.trim())?.trim() ?? null;
  const asked = changes === null ? "changes" : `${changes} ${changes === 1 ? "change" : "changes"}`;
  return { kind: "notice", text: `review asked for ${asked}${finding ? `: ${finding}` : ""}`, about: "review", branch, verdict: "changes", changes, finding };
}

export function acknowledgementOf(turn: Turn): Said | null {
  const [reply] = turn.items;
  if (turn.reason !== "done" || turn.summarised || turn.items.length !== 1 || reply.kind !== "said" || reply.stopped) return null;
  return /^(?:noted|acknowledged|got it|ok(?:ay)?|understood|thanks|thank you)[.!]?$/i.test(reply.text.trim()) ? reply : null;
}

/* brindle's or another agent's message, left out of the person's view. A teammate's note never is. */
const isBehind = (m: Message) => m.from !== null && m.activity?.kind !== "told";

const newTurn = (seq: number, at: number, prompt: Message | null): Turn => ({
  seq, prompt, startsBehind: prompt !== null && isBehind(prompt),
  items: [], start: at, end: null, reason: null, summarised: null,
});

/* The last turn, copied so it can change, with a new one opened first when there is none. */
function lastTurn(turns: Turn[], e: NativeEvent): [Turn[], Turn] {
  const next = turns.slice();
  const last = next.length ? { ...next[next.length - 1], items: next[next.length - 1].items.slice() } : newTurn(e.seq, e.ts, null);
  if (next.length) next[next.length - 1] = last;
  else next.push(last);
  return [next, last];
}

/* `turn`'s step `id`, copied into its block so it can change; null when the call isn't in the turn. */
function stepOf(turn: Turn, id: string): Step | null {
  for (let i = turn.items.length - 1; i >= 0; i--) {
    const item = turn.items[i];
    if (item.kind !== "steps") continue;
    const at = item.steps.findIndex((s) => s.id === id);
    if (at < 0) continue;
    const steps = item.steps.slice();
    steps[at] = { ...steps[at] };
    turn.items[i] = { kind: "steps", steps };
    return steps[at];
  }
  return null;
}

export function reduce(state: Conversation, e: NativeEvent): Conversation {
  if (e.seq <= state.seq) return state;    // already read: a replay overlapping a follow
  const base = { ...state, seq: e.seq, live: "", dseq: 0, backoff: null };
  if (e.type === "backoff") {
    return { ...base, backoff: { id: e.id ?? null, attempt: e.attempt, of: e.of, wait: e.wait_seconds, reason: e.reason, at: e.ts } };
  }
  if (e.type === "turn_start") {
    // Continue re-sending a stopped turn's message: its bubble moves to this turn, which goes on
    // with it, so it shows once and stays with the live turn even when the stopped one folds away.
    const turns = state.turns.slice();
    const prev = turns[turns.length - 1];
    // Older prompts can contain any pasted text. Hide only prompts with a recorded sender.
    let prompt = parseMessage(e.content, e.ts, e.sender ?? "person", e.display_content, e.worker);
    if (e.resumed && prev) {
      prompt = prev.prompt ?? prompt;
      turns[turns.length - 1] = { ...prev, prompt: null };
    }
    return { ...base, turns: [...turns, newTurn(e.seq, e.ts, prompt)] };
  }
  if (e.type === "usage") return { ...base, live: state.live, dseq: state.dseq };
  const [turns, turn] = lastTurn(state.turns, e);
  switch (e.type) {
    case "assistant":
      if (e.content?.trim()) turn.items.push({ kind: "said", text: e.content, at: e.ts, stopped: e.stop_reason === "stopped" });
      break;
    case "tool_call": {
      const step: Step = { id: e.id, name: e.name, args: e.arguments ?? {}, start: e.ts, end: null, result: null, asked: false, request: null };
      const tail = turn.items[turn.items.length - 1];
      if (tail?.kind === "steps") turn.items[turn.items.length - 1] = { kind: "steps", steps: [...tail.steps, step] };
      else turn.items.push({ kind: "steps", steps: [step] });
      break;
    }
    case "permission_request": {
      const step = stepOf(turn, e.tool_call_id);
      if (step) {
        step.asked = true;
        step.request = { id: e.id ?? null, via: e.via ?? null, command: e.command ?? null, pattern: e.pattern ?? null };
      }
      break;
    }
    case "tool_result": {
      const step = stepOf(turn, e.tool_call_id);
      if (step) {
        step.end = e.ts;
        step.result = { content: e.content ?? "", isError: !!e.is_error };
      }
      break;
    }
    case "note":
      if (e.kind === "message") turn.items.push(parseMessage(e.text, e.ts, e.sender, e.display_content, e.worker));
      else if (e.kind === "fold") turn.summarised = { at: e.ts, text: e.text };
      else if (e.kind === "max_steps" || e.kind === "stopped") turn.items.push({ kind: "note", text: e.text, at: e.ts });
      // A nudge is the loop talking to its model, not to anyone reading.
      break;
    case "turn_end":
      turn.end = e.ts;
      turn.reason = e.reason;
      break;
    case "error":
      turn.items.push({ kind: "error", error: e.kind, credential: e.credential, keyEnv: e.key_env,
        message: e.message, at: e.ts });
      break;
  }
  return { ...base, turns };
}

/* Streamed text of the reply being written: only deltas after the last event read, each once. */
export function withDeltas(state: Conversation, deltas: NativeDelta[]): Conversation {
  let { live, dseq } = state;
  for (const d of deltas) {
    if (d.after !== state.seq || d.dseq <= dseq) continue;
    live += d.text;
    dseq = d.dseq;
  }
  return live === state.live ? state : { ...state, live, dseq, backoff: null };
}

export const build = (events: NativeEvent[], deltas: NativeDelta[] = []): Conversation => withDeltas(events.reduce(reduce, EMPTY), deltas);

/* -- reading a conversation ------------------------------------------------ */

export const isOpen = (turn: Turn) => turn.end === null;

/* The call waiting on someone's yes: asked, unanswered, in a turn still running. */
export function pendingPermission(c: Conversation): Step | null {
  const turn = c.turns[c.turns.length - 1];
  if (!turn || !isOpen(turn)) return null;
  for (const item of turn.items) {
    if (item.kind !== "steps") continue;
    const step = item.steps.find((s) => s.asked && !s.result);
    if (step) return step;
  }
  return null;
}

/* The request the running turn is waiting to send again, as Conversation's `resending` line
   draws it: `route` is the header's ("Bedrock us-east-1"), `now` (Unix seconds) counts the wait
   down. `id` is what Retry now sends (null: the wait can't be cut short). */
export function resendingOf(c: Conversation, route: string, now: number | null) {
  const b = c.backoff;
  const turn = c.turns[c.turns.length - 1];
  if (!b || !turn || !isOpen(turn)) return null;
  return {
    id: b.id,
    route,
    status: /\bHTTP (\d{3})\b/.exec(b.reason)?.[1] ?? null,
    attempt: b.attempt,
    of: b.of,
    inSeconds: now == null ? null : Math.max(0, b.wait - Math.max(0, now - b.at)),
  };
}

/* The failure that stopped the last turn, if that is how it ended. */
export function stopped(c: Conversation): Failure | null {
  const turn = c.turns[c.turns.length - 1];
  if (!turn || turn.reason !== "error") return null;
  const failure = [...turn.items].reverse().find((i): i is Failure => i.kind === "error");
  return failure ?? null;
}

/* Turns kept open below the chip when the context was never summarised. */
export const KEEP_TURNS = 12;

/* How the column lays the turns out: the earlier ones in one chip at the top
   (every turn before the one whose context was last summarised, and any past
   KEEP_TURNS), the rule where it was summarised, and the turns shown. */
export function layout(c: Conversation): { folded: Turn[]; summary: { at: number; text: string } | null; shown: Turn[] } {
  let cut = -1;
  c.turns.forEach((t, i) => {
    if (t.summarised) cut = i;
  });
  const summary = cut >= 0 ? c.turns[cut].summarised : null;
  const from = Math.max(cut, 0, c.turns.length - KEEP_TURNS);
  return { folded: c.turns.slice(0, from), summary, shown: c.turns.slice(from) };
}

/* Team chat (s3, UC-65): where each Told-by card is drawn, so that it stays in view when its turn folds.
   A told prompt of a shown turn is drawn as its turn's prompt, above the fold. A told prompt of a turn in
   the folded chip, and a note given from outside the log (Conversation's `told`) that arrived during one
   of those turns or before any, goes under the chip (`early`); a given note that arrived during a shown
   turn goes after that turn's prompt (`byTurn`, by the turn's seq). */
export function toldCards(laid: { folded: Turn[]; shown: Turn[] }, given: Told[] = []): { early: Told[]; byTurn: Map<number, Told[]> } {
  const early: Told[] = [];
  const byTurn = new Map<number, Told[]>();
  for (const turn of laid.folded) {
    const a = turn.prompt?.activity;
    if (a?.kind === "told") early.push({ by: a.by, text: a.text, at: turn.prompt!.at });
  }
  const all = [...laid.folded, ...laid.shown];
  for (const note of given) {
    const turn = [...all].reverse().find((t) => t.start <= note.at);
    if (!turn || laid.folded.includes(turn)) early.push(note);
    else byTurn.set(turn.seq, [...(byTurn.get(turn.seq) ?? []), note]);
  }
  early.sort((a, b) => a.at - b.at);
  return { early, byTurn };
}

/* -- what the person sees ---------------------------------------------------- */

/* Whose conversation it is: a lead's (the session's supervisor) or a worker's. */
export type Role = "lead" | "worker";

/* The worker whose message (its report, brindle's note that its branch merged) the lead's words
   answer: who, on which branch, and how long it had worked, as brindle recorded them with the
   delivery (the event's `worker`), never read from the message's words. */
export interface Credit {
  who: string;
  branch: string | null;
  seconds: number | null;
}

export interface PersonView {
  turns: Turn[];
  /* The lead's words that answer a worker's report, with that worker. */
  credits: Map<Said, Credit>;
  /* A worker's chat: the message that gave it its task (the first, from brindle). */
  task?: Message | null;
}

/* A bare acknowledgement of brindle's note: nothing for the person. */
const ACK = /^(?:noted|acknowledged|got it|ok(?:ay)?|understood|thanks|thank you|on it|will do|review requested|merged|done)[.!]?$/i;
const HANDS_OFF = /^(?:mcp__brindle__)?(?:assign|handoff)$/;
const waiting = (s: Step) => s.asked && !s.result;

/* The conversation as the person sees it. brindle sends the agent everything; what is behind the
   scenes is only left out of the view (the raw view still has it all).

   A lead: a turn brindle or a worker started (its prompt names a sender) keeps only the lead's own
   words, its failures and a call waiting on the person's yes, and is gone when that leaves nothing
   and it has ended. The note itself, the lead's steps and a bare "Noted." aren't drawn. In the
   person's turns, the hand-off (assign, handoff) isn't drawn, nor is mail arriving mid-turn. The
   lead's first words in the turn a worker's report arrives in (or brindle's note that its branch
   merged, which carries the report when the pipeline merges it) are credited to that worker
   until the person writes again.

   A worker: brindle's messages stay, each one quiet line, its task the first (workerTurn).
   With no role, everything is drawn. */
export function forPerson(turns: Turn[], role?: Role): PersonView {
  const credits = new Map<Said, Credit>();
  if (role === "worker") {
    const first = turns[0]?.prompt;
    return { turns: turns.map(workerTurn), credits, task: first && first.from !== null ? first : null };
  }
  if (role !== "lead") return { turns, credits };
  const out: Turn[] = [];
  for (const turn of turns) {
    const { startsBehind } = turn;
    let behind = startsBehind;
    let pendingCredit = turn.prompt?.credit;
    const items: Item[] = [];
    for (const item of turn.items) {
      if (item.kind === "message") {
        behind = isBehind(item);
        if (!behind) {
          pendingCredit = undefined;
          items.push(item);
        } else if (item.credit) pendingCredit = item.credit;
      } else if (item.kind === "steps") {
        const steps = item.steps.filter((s) => waiting(s) || (!startsBehind && !HANDS_OFF.test(s.name)));
        if (steps.length) items.push(steps.length === item.steps.length ? item : { kind: "steps", steps });
      } else if (item.kind === "said") {
        if (behind && !item.stopped && ACK.test(item.text.trim())) continue;
        if (pendingCredit) credits.set(item, pendingCredit);
        pendingCredit = undefined;
        items.push(item);
      } else items.push(item);
    }
    // Two runs of steps that only a hidden one kept apart read as one.
    const merged = items.reduce<Item[]>((acc, i) => {
      const prev = acc[acc.length - 1];
      if (i.kind === "steps" && prev?.kind === "steps") acc[acc.length - 1] = { kind: "steps", steps: [...prev.steps, ...i.steps] };
      else acc.push(i);
      return acc;
    }, []);
    if (startsBehind && !merged.length && !isOpen(turn) && !turn.summarised) continue;
    const changed = startsBehind || merged.length !== turn.items.length || merged.some((i, n) => i !== turn.items[n]);
    out.push(changed ? { ...turn, prompt: startsBehind ? null : turn.prompt, items: merged } : turn);
  }
  return { turns: out, credits };
}

const REPORTS = /^(?:mcp__brindle__)?report_result$/;

/* A turn in a worker's chat as the person sees it: brindle's messages stay, each one quiet line
   (Conversation's WorkerNote), and the worker's own steps and words stay as they are. Its
   report_result calls (brindle's own plumbing) aren't drawn, nor a bare "Noted." to a message. */
export function workerTurn(turn: Turn): Turn {
  let behind = !!turn.prompt && isBehind(turn.prompt);
  const items: Item[] = [];
  for (const item of turn.items) {
    if (item.kind === "message") {
      behind = isBehind(item);
      items.push(item);
    } else if (item.kind === "steps") {
      const steps = item.steps.filter((s) => waiting(s) || !REPORTS.test(s.name));
      if (!steps.length) continue;
      const prev = items[items.length - 1];
      const kept: Steps = steps.length === item.steps.length ? item : { kind: "steps", steps };
      if (prev?.kind === "steps") items[items.length - 1] = { kind: "steps", steps: [...prev.steps, ...kept.steps] };
      else items.push(kept);
    } else if (!(behind && item.kind === "said" && !item.stopped && ACK.test(item.text.trim()))) items.push(item);
  }
  return items.length === turn.items.length && items.every((i, n) => i === turn.items[n]) ? turn : { ...turn, items };
}

/* A finished turn as it folds:its question, its work on one line, and its answer (the last thing it said). */
export function foldOf(turn: Turn): { answer: Said | null; work: Item[]; steps: Step[] } {
  const last = turn.items.length - 1;
  const answer = last >= 0 && turn.items[last].kind === "said" ? (turn.items[last] as Said) : null;
  const work = answer ? turn.items.slice(0, last) : turn.items.slice();
  const steps = work.flatMap((i) => (i.kind === "steps" ? i.steps : []));
  return { answer, work, steps };
}
