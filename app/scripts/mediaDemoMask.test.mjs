import { expect, it } from "vitest";
import { maskProblems } from "../shots/media-demo-mask.mjs";

/* media-demo-check.mjs adds these to the problems it exits non-zero on, so a hit fails the check even when the walkthrough
   passed; a masker that could not run must not read as a clean file either. */
it.each([
  ["a line the masker changes", { status: 1, stdout: "brindle.redact.mask would change 1 line(s): 7\n" }, 1],
  ["a masker that could not start", { status: null, error: new Error("spawn uv ENOENT") }, 1],
  ["a clean file", { status: 0, stdout: "" }, 0],
])("%s", (_name, done, count) => {
  const problems = maskProblems("built.html", () => done);
  expect(problems).toHaveLength(count);
  if (count) expect(problems[0]).toMatch(/redaction check/);
});
