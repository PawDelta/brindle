/* A word-level diff between the text before a change and after it: what was taken out, and what is new. */

export type DiffPart = { kind: "same" | "removed" | "added"; text: string };

/* A word with the space after it, so a change is whole words and not the spaces between. */
const words = (s: string) => s.match(/\s*\S+\s*|\s+/g) ?? [];

export function diffWords(before: string, after: string): DiffPart[] {
  const a = words(before);
  const b = words(after);
  // longest common subsequence over words
  const table = Array.from({ length: a.length + 1 }, () => new Array<number>(b.length + 1).fill(0));
  for (let i = a.length - 1; i >= 0; i--) {
    for (let j = b.length - 1; j >= 0; j--) table[i][j] = a[i] === b[j] ? table[i + 1][j + 1] + 1 : Math.max(table[i + 1][j], table[i][j + 1]);
  }
  const parts: DiffPart[] = [];
  const push = (kind: DiffPart["kind"], text: string) => {
    const last = parts[parts.length - 1];
    if (last && last.kind === kind) last.text += text; else parts.push({ kind, text });
  };
  let i = 0;
  let j = 0;
  while (i < a.length || j < b.length) {
    if (i < a.length && j < b.length && a[i] === b[j]) { push("same", a[i]); i++; j++; }
    else if (j < b.length && (i === a.length || table[i][j + 1] >= table[i + 1][j])) push("added", b[j++]);
    else push("removed", a[i++]);
  }
  return parts;
}

const SENTENCE = /[^.!?]+[.!?]*\s*/g;
const NUMBER_WORDS = ["no", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"];

/* "Changed two sentences": how many sentences of the new text were not in the old. */
export function describeChange(before: string, after: string): string {
  const had = new Set((before.match(SENTENCE) ?? []).map((s) => s.trim()));
  const changed = (after.match(SENTENCE) ?? []).map((s) => s.trim()).filter((s) => s && !had.has(s)).length;
  if (changed === 0) return "Made small changes";
  const n = changed <= 10 ? NUMBER_WORDS[changed] : String(changed);
  return `Changed ${n} sentence${changed === 1 ? "" : "s"}`;
}
