// Replays scripts/windows/probe_scrollback.py's recording into @xterm/headless 6 as PtyTerminal
// writes a psmux view (a history frame sets the scrollback, bytes are written as they came, a
// resize resizes) and compares xterm.js's buffer, every line of it, with each mark's
// `capture-pane -p -S -`.
//
// Usage: node replay_scrollback.mjs <recording.jsonl>, run from a folder where
// `npm install @xterm/headless@6 @xterm/addon-unicode11` has been run (neither is the app's).
import { readFileSync } from "node:fs";
import { createRequire } from "node:module";

const require = createRequire(`${process.cwd()}/`);
const { Terminal } = require("@xterm/headless");
const { Unicode11Addon } = require("@xterm/addon-unicode11");

const records = readFileSync(process.argv[2], "utf8").split("\n").filter(Boolean).map((l) => JSON.parse(l));
const parsed = (term) => new Promise((ok) => term.write("", ok));
let term = null;
let failed = false;
for (const r of records) {
  if (r.t === "open") {
    term?.dispose();
    term = new Terminal({ cols: r.size[0], rows: r.size[1], scrollback: 0, allowProposedApi: true });
    term.loadAddon(new Unicode11Addon());
    term.unicode.activeVersion = "11";
  } else if (r.t === "frame" && r.v.history) {
    term.options.scrollback = Math.max(r.v.history.scrollback, r.v.history.lines);
  } else if (r.t === "bytes") {
    term.write(Buffer.from(r.v, "base64"));
  } else if (r.t === "resize") {
    term.resize(r.v[0], r.v[1]);
  } else if (r.t === "mark") {
    await parsed(term);
    const buffer = term.buffer.active;
    const lines = [];
    for (let y = 0; y < buffer.length; y++) lines.push(buffer.getLine(y).translateToString(true).trimEnd());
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
