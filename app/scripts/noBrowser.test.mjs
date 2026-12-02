import { spawnSync } from "node:child_process";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { browsersBlocked } from "./noBrowserGuard.mjs";

const here = dirname(fileURLToPath(import.meta.url));
const app = resolve(here, "..");
const preload = resolve(here, "noBrowserPreload.cjs");

/* Runs node as a sandboxed worker would: the flag set, the preload in NODE_OPTIONS.
   Everything under test exits before Playwright resolves a browser, so none starts. */
/** @param {string[]} args @param {boolean} [withPreload] */
function asWorker(args, withPreload = true) {
  const env = { ...process.env, BRINDLE_NO_BROWSER: "1", ...(withPreload ? { NODE_OPTIONS: `--require=${preload}` } : {}) };
  return spawnSync(process.execPath, args, { cwd: app, env, encoding: "utf8", timeout: 20000 });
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
    const res = asWorker(["shots/shots.mjs", "--channel", "chrome"], false);
    expect(res.status).toBe(1);
    expect(res.stderr).toContain("browsers are disabled");
  });

  it.each([
    ["a system channel", "{ channel: 'chrome' }"],
    ["an explicit executable", "{ executablePath: '/nonexistent/chrome' }"],
  ])("a new script launching %s is stopped by the preload before Playwright loads", (_name, opts) => {
    const cjs = asWorker(["-e", `require('@playwright/test').chromium.launch(${opts})`]);
    expect(cjs.status).toBe(1);
    expect(cjs.stderr).toContain("browsers are disabled");
    const esm = asWorker(["--input-type=module", "-e", `const { chromium } = await import('@playwright/test'); await chromium.launch(${opts})`]);
    expect(esm.status).toBe(1);
    expect(esm.stderr).toContain("browsers are disabled");
  });

  it("the preload leaves other node programs alone", () => {
    const res = asWorker(["-e", "console.log('ok')"]);
    expect(res.status).toBe(0);
    expect(res.stdout).toContain("ok");
  });
});
