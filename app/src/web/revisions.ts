/* History for the web host: the Library's revisions and sign-offs as the History menu lists them
   (shared_reader.timeline), and what changed between a revision and the one before it
   (plan_docs.compare_revisions). The Library serves each revision; the change is worked out here,
   as the daemon works it out for the app. */

import type { DocHistoryEntry, DocRevisionComparison } from "../api/client";
import { content, PERSON, type View } from "./libraryView";

const isObj = (raw: unknown): raw is View => typeof raw === "object" && raw !== null && !Array.isArray(raw);
const list = (raw: unknown): unknown[] => (Array.isArray(raw) ? raw : []);
const at = (raw: unknown) => (typeof raw === "number" ? raw : 0);
const who = (sub: unknown, me: string) => (sub === me ? PERSON : String(sub));

export function timeline(view: View, me: string): { events: DocHistoryEntry[] } {
  const events: DocHistoryEntry[] = [
    ...list(view.revisions).flatMap((r) => isObj(r) && Number.isInteger(r.rev) ? [{
      id: `revision:${r.rev}`, kind: "revision" as const, actor: who(r.author, me), rev: r.rev as number, version: null, at: at(r.at),
      source: typeof r.source === "string" ? r.source : undefined, changed: list(r.changed),
    }] : []),
    ...list(view.sign_offs).flatMap((s) => isObj(s) && Number.isInteger(s.rev) && typeof s.sub === "string" ? [{
      id: `sign_off:${s.rev}:${s.sub}`, kind: "sign_off" as const, actor: who(s.sub, me), rev: s.rev as number, version: null, at: at(s.at),
    }] : []),
  ] as DocHistoryEntry[];
  return { events: events.sort((a, b) => b.at - a.at || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0)) };
}

type Op = [kind: "replace" | "delete" | "insert", a: number, b: number, x: number, y: number];

/* Where two texts differ, word by word, in character offsets: difflib's opcodes without "equal". */
export function opcodes(left: string, right: string): Op[] {
  if (left === right) return [];
  const a = left.match(/\s+|[^\s]+/g) ?? [], b = right.match(/\s+|[^\s]+/g) ?? [];
  let lo = 0;
  while (lo < a.length && lo < b.length && a[lo] === b[lo]) lo++;
  let ha = a.length, hb = b.length;
  while (ha > lo && hb > lo && a[ha - 1] === b[hb - 1]) { ha--; hb--; }
  const offA = [0], offB = [0];
  for (const t of a) offA.push(offA[offA.length - 1] + t.length);
  for (const t of b) offB.push(offB[offB.length - 1] + t.length);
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
    changes.push({
      section: id, before: old ?? null, after: now ?? null,
      spans: opcodes(left, right).map(([kind, a, b, x, y]) => ({ kind, before_start: a, before_end: b, start: x, end: y, before: left.slice(a, b), after: right.slice(x, y) })),
    });
  }
  return {
    revision: current, previous, changes, baseline_available: baseline,
    document: [...after].map(([id, s]) => ({ id, ...s })),
  } as unknown as DocRevisionComparison;
}
