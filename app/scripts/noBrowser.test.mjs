import { spawnSync } from "node:child_process";
import { existsSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync, chmodSync } from "node:fs";
import Module from "node:module";
import { tmpdir } from "node:os";
import { delimiter, dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from "vitest";
import { browsersBlocked } from "./noBrowserGuard.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const app = resolve(here, "..");
// The preload ships with brindle (src/brindle/data/no_browser), not with any one repo.
const preload = resolve(app, "..", "src", "brindle", "data", "no_browser", "preload.cjs");
// Node reads a backslash in NODE_OPTIONS' quotes as an escape, so a Windows path's are doubled (as providers.py does).
const quotedPreload = preload.replace(/\\/g, "\\\\").replace(/"/g, '\\"');

/* A fake Playwright whose launch only writes a marker file, so a guard that regresses
   shows up as a marker instead of a Chrome crash dialog. */
let fixture = "";
const marker = () => join(fixture, "launched");
beforeAll(() => {
  fixture = mkdtempSync(join(tmpdir(), "no-browser-"));
  for (const pkg of ["@playwright/test", "playwright-core"]) {
    const dir = join(fixture, "node_modules", pkg);
    mkdirSync(dir, { recursive: true });
    writeFileSync(join(dir, "package.json"), JSON.stringify({ name: pkg, main: "index.js" }));
    writeFileSync(
      join(dir, "index.js"),
      `const fs = require("node:fs");
exports.chromium = { launch: async (opts) => { fs.writeFileSync(${JSON.stringify(join(fixture, "launched"))}, JSON.stringify(opts)); } };\n`,
    );
  }
});
// An alias into the package that doesn't say "node_modules" or "playwright" in its request.
beforeAll(() => {
  mkdirSync(join(fixture, "lib"));
  symlinkSync(join(fixture, "node_modules", "playwright-core"), join(fixture, "lib", "pw"));
  // A fake npx: if the shots runner got as far as `npx playwright screenshot`, it leaves a mark.
  mkdirSync(join(fixture, "bin"));
  writeFileSync(join(fixture, "bin", "npx"), `#!/bin/sh\necho reached > ${JSON.stringify(join(fixture, "npx-reached"))}\n`);
  chmodSync(join(fixture, "bin", "npx"), 0o755);
});
afterAll(() => rmSync(fixture, { recursive: true, force: true }));
afterEach(() => rmSync(marker(), { force: true }));

/** Runs node in the fixture as a sandboxed worker would (flag set, preload in NODE_OPTIONS).
 * @param {string[]} args @param {{ flag?: boolean, legacy?: boolean, preserve?: boolean }} [opts] */
function asWorker(args, { flag = true, legacy = false, preserve = false } = {}) {
  const env = {
    ...process.env, BRINDLE_NO_BROWSER_LEGACY_HOOKS: "", NODE_OPTIONS: `--require="${quotedPreload}"${preserve ? " --preserve-symlinks" : ""}`,
    ...(flag ? { BRINDLE_NO_BROWSER: "1" } : { BRINDLE_NO_BROWSER: "" }),
    ...(legacy ? { BRINDLE_NO_BROWSER_LEGACY_HOOKS: "1" } : {}),
  };
  return spawnSync(process.execPath, args, { cwd: fixture, env, encoding: "utf8", timeout: 20000 });
}

describe("browser block for sandboxed workers", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    vi.resetModules();
  });

  it("guard exits before any launch when BRINDLE_NO_BROWSER is set, and only then", async () => {
    expect(browsersBlocked({})).toBe(false);
    vi.stubEnv("BRINDLE_NO_BROWSER", "1");
    const exit = vi.spyOn(process, "exit").mockImplementation(() => /** @type {never} */ (undefined));
    vi.spyOn(console, "error").mockImplementation(() => {});
    await import("./noBrowser.mjs");
    expect(exit).toHaveBeenCalledWith(1);
  });

  it("the shots runner with --channel chrome exits at once, before setup or launch", () => {
    const res = spawnSync(process.execPath, ["shots/shots.mjs", "--channel", "chrome"], {
      cwd: app, env: { ...process.env, BRINDLE_NO_BROWSER: "1", PATH: `${join(fixture, "bin")}${delimiter}${process.env.PATH}` }, encoding: "utf8", timeout: 20000,
    });
    expect(res.status).toBe(1);
    expect(res.stderr).toContain("browsers are disabled");
    expect(existsSync(join(fixture, "npx-reached"))).toBe(false);
  });

  it("without BRINDLE_NO_BROWSER the preload does nothing, so the fake launch runs", () => {
    const res = asWorker(["-e", `require("@playwright/test").chromium.launch({ channel: "chrome" })`], { flag: false });
    expect(res.status).toBe(0);
    expect(existsSync(marker())).toBe(true);
  });

  const hasRegisterHooks = typeof Module.registerHooks === "function";
  describe.each([["registerHooks", false], ["Node 20 fallback", true]])("%s", (mode, legacy) => it.skipIf(!legacy && !hasRegisterHooks).each([
    ["require by package name", ["-e", `require("@playwright/test").chromium.launch({ channel: "chrome" })`]],
    ["import by package name", ["--input-type=module", "-e", `const { chromium } = await import("playwright-core"); await chromium.launch({ executablePath: "/x/chrome" })`]],
    ["require by path into the package", ["-e", `require("./node_modules/playwright-core/index.js").chromium.launch({ channel: "chrome" })`]],
    ["import by path into the package", ["--input-type=module", "-e", `const m = await import("./node_modules/@playwright/test/index.js"); await m.default.chromium.launch({ channel: "chrome" })`]],
    ["require through an alias into the package", ["-e", `require("./lib/pw/index.js").chromium.launch({ channel: "chrome" })`]],
  ])("a script that loads Playwright (%s) exits before any launch", (_name, args) => {
    const res = asWorker(args, { legacy });
    expect(res.status).toBe(1);
    expect(res.stderr).toContain("browsers are disabled");
    expect(existsSync(marker())).toBe(false);
  }));

  it("the fallback also stops an alias kept as an alias by --preserve-symlinks", () => {
    const res = asWorker(["-e", `require("./lib/pw/index.js").chromium.launch({ channel: "chrome" })`], { legacy: true, preserve: true });
    expect(res.status).toBe(1);
    expect(existsSync(marker())).toBe(false);
  });

  it("the preload leaves other node programs alone", () => {
    const res = asWorker(["-e", "console.log('ok')"]);
    expect(res.status).toBe(0);
    expect(res.stdout).toContain("ok");
  });
});
