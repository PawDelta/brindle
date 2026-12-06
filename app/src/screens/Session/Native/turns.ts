/* The native event stream (events.ts) folded into turns: what was asked, and
   everything done about it in order: what the agent said, its runs of tool
   calls, messages that arrived mid-turn, and how it ended. `reduce` takes one
   event at a time, so a replay and a live follow build the same thing; it
   copies only the turn an event touches. */

import type { NativeDelta, NativeEvent } from "./events";

/* Who sent a message: null for the person; else the agent (its profile) or "brindle". */
export interface Message {
  kind: "message";
  text: string;
  from: string | null;
  at: number;
  activity?: { kind: "notice"; text: string; raw: string } | { kind: "report"; branch: string | null; summary: string };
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
  /* What started it; null for a transcript that begins mid-turn. */
  prompt: Message | null;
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
function parseMessage(raw: string, at: number, sender?: string, display = raw): Message {
  let text = display.replace(/\r\n?/g, "\n").trim();
  if (sender === "person") return { kind: "message", text, from: null, at };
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
    return { kind: "notice", text: `${profile} started${branch ? ` on ${branch}` : ""}`, raw };
  }
  const report = /^(?:Assigned task finished|[\w-]+ reported)(?: on branch `?([^`\s:]+)`?(?: \(workspace [^)]+\))?)?:\s*([\s\S]*)$/.exec(head);
  if (report && sender !== "brindle") {
    // What the worker wrote stays as written (a commit hash, an indented command); `tidy` is for a preview of it.
    return { kind: "report", branch: report[1] ?? null, summary: (details?.[1] || report[2]).trim() };
  }
  const system = sender === "brindle" || /^\[brindle(?: [^\]]+)?\]/i.test(head);
  const bodyText = tidy(head.replace(/^\[brindle(?: [^\]]+)?\]\s*/i, "")).replace(/`([^`]+)`/g, "$1").replace(/\s+/g, " ");
  return { kind: "notice", text: system ? bodyText || "Message from brindle" : `${who(sender)} · ${bodyText}`, raw };
}

export function acknowledgementOf(turn: Turn): Said | null {
  const [reply] = turn.items;
  if (turn.reason !== "done" || turn.summarised || turn.items.length !== 1 || reply.kind !== "said" || reply.stopped) return null;
  return /^(?:noted|acknowledged|got it|ok(?:ay)?|understood|thanks|thank you)[.!]?$/i.test(reply.text.trim()) ? reply : null;
}

const newTurn = (seq: number, at: number, prompt: Message | null): Turn => ({ seq, prompt, items: [], start: at, end: null, reason: null, summarised: null });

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
    let prompt = parseMessage(e.content, e.ts, e.sender, e.display_content);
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
      if (e.kind === "message") turn.items.push(parseMessage(e.text, e.ts, e.sender, e.display_content));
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

/* A finished turn as it folds: its question, its work on one line, and its answer (the last thing it said). */
export function foldOf(turn: Turn): { answer: Said | null; work: Item[]; steps: Step[] } {
  const last = turn.items.length - 1;
  const answer = last >= 0 && turn.items[last].kind === "said" ? (turn.items[last] as Said) : null;
  const work = answer ? turn.items.slice(0, last) : turn.items.slice();
  const steps = work.flatMap((i) => (i.kind === "steps" ? i.steps : []));
  return { answer, work, steps };
}
