/* The redaction half of the Media demo check, dev only: the built file must not hold a line brindle's log masker
   (brindle.redact.mask) would change. scripts/media_demo_mask.py does the masking; this runs it and turns what it says
   into problems for media-demo-check.mjs, so that check fails on a redaction hit even when the walkthrough passes. */

import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const root = resolve(dirname(fileURLToPath(import.meta.url)), "..", "..");

/** @typedef {{ status: number | null, stdout?: string, stderr?: string, error?: Error }} MaskRun */

/** @param {string} file @returns {MaskRun} */
const runMask = (file) => spawnSync("uv", ["run", "python", "scripts/media_demo_mask.py", file], { cwd: root, encoding: "utf8" });

/* The problems found in `file`: none only when the masker ran and changed no line. A masker that could not run is a problem too. */
/** @param {string} file @param {(file: string) => MaskRun} [run] @returns {string[]} */
export function maskProblems(file, run = runMask) {
  const done = run(file);
  if (done.error || done.status === null) return [`redaction check could not run: ${done.error?.message ?? "no exit status"}`];
  if (done.status === 0) return [];
  return [`redaction check failed: ${(done.stdout || done.stderr || "no output").trim().split("\n")[0]}`];
}
