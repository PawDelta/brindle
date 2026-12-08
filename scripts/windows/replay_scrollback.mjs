// Replays scripts/windows/probe_scrollback.py's recording into @xterm/headless 6 as PtyTerminal
// writes a psmux view (a history frame sets the scrollback, bytes are written as they came, a
// resize resizes) and compares xterm.js's buffer, every line of it, with each mark's
// `capture-pane -p -S -`. A mark with "check" (the drag and native probes) instead counts the
// answer's tokens (L07w12) in xterm.js's buffer and in psmux's capture: each once, and no row
// holding a piece of one (a word tail left by a cut row).
//
// Usage: node replay_scrollback.mjs <recording.jsonl> [folder], run from (or naming) a folder where
// `npm install @xterm/headless@6 @xterm/addon-unicode11` has been run (neither is the app's).
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(`${process.argv[3] ?? process.cwd()}/`);   // [modules folder]
const { Terminal } = require("@xterm/headless");
const { Unicode11Addon } = require("@xterm/addon-unicode11");

const records = readFileSync(process.argv[2], "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
const parsed = (term) => new Promise((ok) => term.write("", ok));
const TOKEN = /^L\d{2,3}(w(0[1-9]|1[0-8]))?$/;
// A piece of a token: what a row cut at the pane's width leaves on either side.
const PIECE = /^(L\d{0,3}w?\d?|\d{0,3}w\d{1,2}|\d{1,3}w?|w\d{0,2})$/;

// Each of the answer's `lines` lines' tokens counted, and the rows holding a piece of one, in rows joined where
// xterm.js soft-wrapped them.
// A recording's "check": the answer's line count (L007w12), or true for the first probes' 30 lines (L07w12).
function tokens(rows, check) {
  const lines = check === true ? 30 : check;
  const digits = check === true ? 2 : 3;
  const counts = new Map();
  const pieces = [];
  for (const row of rows) {
    for (const word of row.split(/\s+/).filter(Boolean)) {
      const bare = word.replace(/^[^\w]+|[^\w]+$/g, "");
      if (TOKEN.test(bare)) counts.set(bare, (counts.get(bare) ?? 0) + 1);
      else if (bare && PIECE.test(bare) && row.trim().length < 10) pieces.push(row.trim());
    }
  }
  let once = 0;
  const twice = [];
  const missing = [];
  let most = 0;
  for (let n = 1; n <= lines; n++) {
    for (let w = 0; w <= 18; w++) {
      const t = `L${String(n).padStart(digits, "0")}${w ? `w${String(w).padStart(2, "0")}` : ""}`;
      const c = counts.get(t) ?? 0;
      most = Math.max(most, c);
      if (c === 1) once++;
      else if (c === 0) missing.push(t);
      else twice.push(`${t}x${c}`);
    }
  }
  return { once, all: lines * 19, most, twice, missing, pieces };
}

// How the answer's lines are wrapped in xterm.js's buffer at ``cols``: for each line (the rows holding its tokens,
// L007...), the rows it takes and the widest of them. A line is wrapped narrower than ``cols`` when a row and the
// next one's first word would have fit in one row. Each line's last occurrence counts (a redraw is below its
// earlier copy).
function widths(buffer, cols) {
  const rows = new Map();      // line number -> [y, text] of its last copy's rows
  let last = null;
  for (let y = 0; y < buffer.length; y++) {
    const text = buffer.getLine(y).translateToString(true).trimEnd();
    const m = text.match(/\bL(\d{3})(w\d{2})?\b/);
    if (!m) { last = null; continue; }
    const n = Number(m[1]);
    if (last !== n) rows.set(n, []);
    rows.get(n).push([y, text]);
    last = n;
  }
  const narrow = [];
  const counts = {};
  for (const [n, list] of rows) {
    counts[list.length] = (counts[list.length] ?? 0) + 1;
    const fits = list.slice(1).some(([, t], i) => list[i][1].length + 1 + t.trim().split(/\s+/)[0].length <= cols);
    if (fits) narrow.push(`L${String(n).padStart(3, "0")}:${list.length} rows, widest ${Math.max(...list.map(([, t]) => t.length))}`);
  }
  return `widths at ${cols}: ${rows.size} lines, rows per line ${JSON.stringify(counts)}, ${narrow.length} wrapped narrower than ${cols} ${JSON.stringify(narrow.slice(0, 8))}`;
}

const say = (what, r) =>
  `${what}: ${r.once}/${r.all} once, at most ${r.most} times, ${r.twice.length} more than once ${JSON.stringify(r.twice.slice(0, 6))}, ` +
  `${r.missing.length} missing ${JSON.stringify(r.missing.slice(0, 6))}, ${r.pieces.length} fragment rows ${JSON.stringify(r.pieces.slice(0, 8))}`;

let term = null;
let failed = false;
for (const r of records) {
  if (r.t === "open") {
    term?.dispose();
    term = new Terminal({ cols: r.size[0], rows: r.size[1], scrollback: r.scrollback ?? 0, allowProposedApi: true });
    term.loadAddon(new Unicode11Addon());
    term.unicode.activeVersion = "11";
  } else if (r.t === "frame" && r.v.history) {
    term.options.scrollback = Math.max(r.v.history.scrollback, r.v.history.lines);
  } else if (r.t === "bytes") {
    term.write(Buffer.from(r.v, "base64"));
  } else if (r.t === "resize") {
    await parsed(term);
    term.resize(r.v[0], r.v[1]);
  } else if (r.t === "mark") {
    await parsed(term);
    const buffer = term.buffer.active;
    const lines = [];
    const logical = [];
    for (let y = 0; y < buffer.length; y++) {
      const line = buffer.getLine(y);
      const text = line.translateToString(true).trimEnd();
      lines.push(text);
      if (line.isWrapped && logical.length) logical[logical.length - 1] += line.translateToString(true);
      else logical.push(line.translateToString(true));
    }
    if (r.check) {
      const seen = tokens(logical, r.check);
      const ok = seen.once === seen.all && !seen.pieces.length;
      failed ||= !ok;
      console.log(`${r.name} (${r.size.join("x")}): ${ok ? "CLEAN" : "BAD"} xterm ${lines.length} lines (${buffer.type})`);
      console.log("   " + say("xterm", seen));
      if (r.capture.length) console.log("   " + say(`psmux (${r.psmux.join(" ")})`, tokens(r.capture, r.check)));
      console.log("   " + widths(buffer, r.size[0]));
      continue;
    }
    const want = r.capture.map((l) => l.trimEnd());
    let same = 0;
    const differ = [];
    for (let y = 0; y < Math.max(lines.length, want.length); y++) {
      if (lines[y] === want[y]) same++;
      else if (differ.length < 5) differ.push({ y, xterm: lines[y]?.slice(0, 60), psmux: want[y]?.slice(0, 60) });
    }
    const equal = same === want.length && lines.length === want.length;
    failed ||= !equal;
    console.log(`${r.name}: ${equal ? "EQUAL" : "DIFFERENT"} xterm ${lines.length} lines (${buffer.type}), psmux ${want.length}; ${same} the same; psmux says ${r.psmux.join(" ")}`);
    for (const d of differ) console.log("   ", JSON.stringify(d));
  }
}
process.exit(failed ? 1 : 0);
