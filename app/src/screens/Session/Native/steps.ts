/* How a tool call reads on its row: a verb in its own column (so targets line
   up), the target, and how it went. Colour is the outcome's alone. The tools
   are the native loop's (brindle/native/tools.py, runner.py). Verbs fit the
   46px column at 13px. */

import type { Step } from "./turns";

const VERBS: Record<string, string> = {
  Read: "Read",
  Write: "Write",
  Edit: "Edit",
  Bash: "Run",
  Glob: "Find",
  Grep: "Grep",
  Diagnostics: "Check",
  Definition: "Define",
  References: "Refs",
  send_message: "Send",
  report_result: "Report",
  submit_review: "Review",
  workspace_diff: "Diff",
  read_analysis_doc: "Read",
  assign: "Assign",
  handoff: "Assign",
};

export const verbOf = (name: string) => VERBS[name] ?? name;

const str = (v: unknown) => (typeof v === "string" ? v : v == null ? "" : JSON.stringify(v));

/* What the call acts on, on one line. */
export function targetOf(step: Step): string {
  const a = step.args;
  switch (step.name) {
    case "Bash":
      return str(a.command);
    case "Glob":
    case "Grep":
      return [str(a.pattern), a.path ? `in ${str(a.path)}` : ""].filter(Boolean).join(" ");
    case "send_message":
      return `${str(a.to_agent_id)} · ${str(a.message).split("\n")[0]}`;
    case "report_result":
    case "submit_review":
      return str(a.result ?? a.summary).split("\n")[0];
    case "read_analysis_doc":
      return str(a.doc);
    case "workspace_diff":
      return str(a.workspace) || "this branch";
    case "assign":
    case "handoff":
      return str(a.task).split("\n")[0];
    default:
      if (typeof a.path === "string") return a.path;
      return Object.entries(a).map(([k, v]) => `${k}=${str(v)}`).join(" ");
  }
}

/* Whether the target is code (a path, a command) and set in mono, or words. */
export const targetIsCode = (step: Step) => !["send_message", "report_result", "submit_review", "assign", "handoff"].includes(step.name);

export type Outcome =
  | { kind: "pass"; text?: string }
  | { kind: "fail"; text: string }
  | { kind: "running" }
  | { kind: "asked" }
  | { kind: "diff"; add: number; del: number }
  | null;

/* A diff of an Edit or Write as unified lines (" ", "-", "+"), with what it adds and removes.
   An Edit's old and new text share their first and last lines when the agent quoted
   them to make the match unique: those stay as context. */
export function diffOf(step: Step): { lines: string[]; add: number; del: number } | null {
  const a = step.args;
  if (step.name === "Write" && typeof a.content === "string") {
    const lines = splitLines(a.content);
    return { lines: lines.map((l) => `+${l}`), add: lines.length, del: 0 };
  }
  if (step.name !== "Edit" || typeof a.old_string !== "string" || typeof a.new_string !== "string") return null;
  const old = splitLines(a.old_string);
  const neu = splitLines(a.new_string);
  let head = 0;
  while (head < old.length && head < neu.length && old[head] === neu[head]) head++;
  let tail = 0;
  while (tail < old.length - head && tail < neu.length - head && old[old.length - 1 - tail] === neu[neu.length - 1 - tail]) tail++;
  const removed = old.slice(head, old.length - tail);
  const added = neu.slice(head, neu.length - tail);
  return {
    lines: [...old.slice(0, head).map((l) => ` ${l}`), ...removed.map((l) => `-${l}`), ...added.map((l) => `+${l}`), ...old.slice(old.length - tail).map((l) => ` ${l}`)],
    add: added.length,
    del: removed.length,
  };
}

const splitLines = (text: string) => {
  const lines = text.replace(/\r\n?/g, "\n").split("\n");
  if (lines.length > 1 && lines[lines.length - 1] === "") lines.pop();
  return lines;
};

/* A test runner's summary in the output ("1 failed", "214 passed"), as the outcome's words. */
function testCount(content: string, word: "failed" | "passed"): string | undefined {
  const m = [...content.matchAll(new RegExp(String.raw`(\d+) ${word}`, "g"))].pop();
  return m ? `${m[1]} ${word}` : undefined;
}

const DENIED = /is not permitted by this worker's permissions/;

export function outcomeOf(step: Step): Outcome {
  if (!step.result) return step.asked ? { kind: "asked" } : { kind: "running" };
  const { content, isError } = step.result;
  if (isError) {
    if (DENIED.test(content)) return { kind: "fail", text: "denied" };
    if (step.name === "Edit") return { kind: "fail", text: "not applied" };
    if (step.name === "Write") return { kind: "fail", text: "not written" };
    if (step.name === "Bash") {
      const exit = /\[exit code (\d+)\]\s*$/.exec(content);
      const timedOut = /\[timed out after (\d+)s\]\s*$/.exec(content);
      return { kind: "fail", text: testCount(content, "failed") ?? (timedOut ? "timed out" : exit ? `exit ${exit[1]}` : "failed") };
    }
    return { kind: "fail", text: "failed" };
  }
  const diff = diffOf(step);
  if (diff) return { kind: "diff", add: diff.add, del: diff.del };
  if (step.name === "Bash") return { kind: "pass", text: testCount(content, "passed") };
  if (step.name === "Read" || step.name === "Glob" || step.name === "Grep") return null;
  return { kind: "pass" };
}

/* What a call brought back, as the lines its row opens on. */
export function outputOf(step: Step): string[] {
  const text = step.result?.content ?? "";
  if (!text || text === "(no output)") return [];
  return splitLines(text);
}

/* A duration in seconds, short: 1.4s, 12s, 2m 10s, 1h 05m. */
export function duration(seconds: number): string {
  if (seconds < 10) return `${(Math.floor(seconds * 10) / 10).toFixed(1)}s`;
  if (seconds < 60) return `${Math.floor(seconds)}s`;
  const m = Math.floor(seconds / 60);
  if (m < 60) return `${m}m ${String(Math.floor(seconds % 60)).padStart(2, "0")}s`;
  return `${Math.floor(m / 60)}h ${String(m % 60).padStart(2, "0")}m`;
}

/* A step's time, shown only at a second or more: how long it took, or how long it has run so far. */
export function stepTime(step: Step, now: number | null): string | null {
  const end = step.end ?? now;
  if (end === null) return null;
  const s = end - step.start;
  return s >= 1 ? duration(s) : null;
}

/* Lines past this are behind "Show N more". */
export const CAP = 24;
