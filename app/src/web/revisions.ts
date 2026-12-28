/* History for the web host: the Library's revisions and sign-offs as the History menu lists them
   (shared_reader.timeline), and what changed between a revision and the one before it
   (plan_docs.compare_revisions). The Library serves each revision; the change is worked out here,
   as the daemon works it out for the app. */

import type { DocHistoryEntry, DocRevisionComparison } from "../api/client";
import { approvalNumber, content, gate, PERSON, type View } from "./libraryView";

const isObj = (raw: unknown): raw is View => typeof raw === "object" && raw !== null && !Array.isArray(raw);
const list = (raw: unknown): unknown[] => (Array.isArray(raw) ? raw : []);
const at = (raw: unknown) => (typeof raw === "number" ? raw : 0);
const who = (sub: unknown, me: string) => (sub === me ? PERSON : String(sub));

export function timeline(view: View, me: string): { events: DocHistoryEntry[] } {
  const revisions = list(view.revisions).filter((r): r is View & { rev: number } => isObj(r) && Number.isInteger(r.rev));
  const signatures = list(view.sign_offs).flatMap((s): DocHistoryEntry[] =>
    isObj(s) && typeof s.rev === "number" && Number.isInteger(s.rev) && typeof s.sub === "string" ? [{
      id: `sign_off:${s.rev}:${s.sub}`, kind: "sign_off", actor: who(s.sub, me), rev: s.rev, version: null, at: at(s.at),
    }] : []);
  const events: DocHistoryEntry[] = [
    ...revisions.map((r) => ({
      id: `revision:${r.rev}`, kind: "revision" as const, actor: who(r.author, me), rev: r.rev, version: null, at: at(r.at),
      source: typeof r.source === "string" ? r.source : undefined,
      changed: list(r.changed).filter((value): value is string => typeof value === "string"),
    })),
    ...revisions.filter((r) => r.source === "freeze").map((r) => ({
      id: `freeze:${r.rev}`, kind: "freeze" as const, actor: who(r.author, me), rev: r.rev, version: approvalNumber(view, r.rev), at: at(r.at),
    })),
    ...signatures,
  ];

  // The Library records every "Request changes" as a durable event that resolving the thread, a new
  // revision or an approval never removes: those are the rows, however the review gate stands now.
  if (Array.isArray(view.change_requests)) {
    for (const e of view.change_requests) {
      if (!isObj(e) || typeof e.by !== "string" || !Number.isInteger(e.rev) || !Number.isInteger(e.thread)) continue;
      events.push({ id: `changes:${e.thread}`, kind: "changes", actor: who(e.by, me), rev: e.rev as number, version: null, at: at(e.at) });
    }
    return { events: events.sort((a, b) => b.at - a.at || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0)) };
  }

  // An older Library has no such events: its request is an overview comment. Match the newest open
  // overview comment from each reviewer across revisions, even when a new review is waiting.
  const requesting = new Set(gate(view, me, "history").reviewers?.flatMap((r) =>
    r.status === "changes_requested" ? r.sub ? [r.sub] : r.changes_by ?? [] : []));
  const approved = new Map(signatures.filter((s) => s.rev === view.rev).map((s) => [s.actor, s.at]));
  const requests = new Map<string, DocHistoryEntry>();
  for (const t of list(view.threads)) {
    if (!isObj(t) || typeof t.author !== "string" || !requesting.has(t.author) ||
        t.status !== "open" || t.kind !== "comment" || t.question || !Number.isInteger(t.id) ||
        !isObj(t.anchor) || t.anchor.kind !== "section" || (t.anchor.section && t.anchor.section !== "lede")) continue;
    const latest = requests.get(t.author);
    const actor = who(t.author, me);
    const when = at(t.at);
    const signedAt = approved.get(actor);
    if ((latest && when < latest.at) || (signedAt !== undefined && when <= signedAt)) continue;
    requests.set(t.author, {
      id: `changes:${t.id}`, kind: "changes", actor,
      rev: typeof t.rev === "number" ? t.rev : null, version: null, at: when,
    });
  }
  events.push(...requests.values());
  return { events: events.sort((a, b) => b.at - a.at || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0)) };
}

type Op = [kind: "replace" | "delete" | "insert", a: number, b: number, x: number, y: number];

/* Where two texts differ, word by word, in Unicode code points, as in plan_docs.compare_revisions. */
export function opcodes(left: string, right: string): Op[] {
  if (left === right) return [];
  const a = left.match(/\s+|[^\s]+/g) ?? [], b = right.match(/\s+|[^\s]+/g) ?? [];
  let lo = 0;
  while (lo < a.length && lo < b.length && a[lo] === b[lo]) lo++;
  let ha = a.length, hb = b.length;
  while (ha > lo && hb > lo && a[ha - 1] === b[hb - 1]) { ha--; hb--; }
  const offA = [0], offB = [0];
  for (const t of a) offA.push(offA[offA.length - 1] + Array.from(t).length);
  for (const t of b) offB.push(offB[offB.length - 1] + Array.from(t).length);
  const n = ha - lo, m = hb - lo;
  // The middle, matched by longest common subsequence; one replacement when it is too big to match.
  const pairs: [number, number][] = [];
  if (n && m && n * m <= 4_000_000) {
    const table = Array.from({ length: n + 1 }, () => new Uint32Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) {
      table[i][j] = a[lo + i] === b[lo + j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
    }
    for (let i = 0, j = 0; i < n && j < m;) {
      if (a[lo + i] === b[lo + j]) { pairs.push([lo + i, lo + j]); i++; j++; }
      else if (table[i + 1][j] >= table[i][j + 1]) i++;
      else j++;
    }
  }
  pairs.push([ha, hb]);
  const out: Op[] = [];
  let i = lo, j = lo;
  for (const [pi, pj] of pairs) {
    if (pi > i || pj > j) out.push([pi > i && pj > j ? "replace" : pi > i ? "delete" : "insert", offA[i], offA[pi], offB[j], offB[pj]]);
    i = pi + 1; j = pj + 1;
  }
  return out;
}

type Revision = ReturnType<typeof content> & { rev: number };
type Part = { title: string; markdown: string; kind?: string; caption?: string | null };

function parts(r: Revision | null): Map<string, Part> {
  const out = new Map<string, Part>([["lede", { markdown: r?.lede ?? "", title: "Overview" }]]);
  for (const s of r?.sections ?? []) out.set(s.id, s as Part);
  for (const d of r?.decisions ?? []) {
    const lines = [d.challenge ?? "", d.mine ? `Proposed option: ${d.mine}` : ""];
    for (const o of d.options) lines.push(`${o.id}: ${o.label}`, o.detail ?? "", ...o.pros.map((p) => `+ ${p}`), ...o.cons.map((p) => `− ${p}`), ...o.touches);
    out.set(`decision:${d.id}`, { title: d.title, markdown: lines.filter(Boolean).join("\n") });
  }
  if (r?.ask) out.set("ask", { title: "Question", markdown: r.ask });
  return out;
}

const same = (x?: Part, y?: Part) => JSON.stringify(x ?? null) === JSON.stringify(y ?? null);

export function compare(current: Revision, previous: Revision | null): DocRevisionComparison {
  const baseline = previous !== null || current.rev === 1;
  const before = parts(previous), after = parts(current);
  const changes = [];
  for (const id of new Set([...after.keys(), ...before.keys()])) {
    const old = before.get(id), now = after.get(id);
    if (same(old, now) || !baseline) continue;
    const left = old?.markdown ?? "", right = now?.markdown ?? "";
    const leftChars = Array.from(left), rightChars = Array.from(right);
    changes.push({
      section: id, before: old ?? null, after: now ?? null,
      spans: opcodes(left, right).map(([kind, a, b, x, y]) => ({
        kind, before_start: a, before_end: b, start: x, end: y,
        before: leftChars.slice(a, b).join(""), after: rightChars.slice(x, y).join(""),
      })),
    });
  }
  return {
    revision: current, previous, changes, baseline_available: baseline,
    document: [...after].map(([id, s]) => ({ id, ...s })),
  } as unknown as DocRevisionComparison;
}
