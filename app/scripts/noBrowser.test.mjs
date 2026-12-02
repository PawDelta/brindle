import { readFileSync, readdirSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { afterEach, describe, expect, it, vi } from "vitest";
import { browsersBlocked } from "./noBrowserGuard.mjs";

const here = dirname(fileURLToPath(import.meta.url));

describe("browser block for sandboxed workers", () => {
  afterEach(() => {
    vi.unstubAllEnvs();
    vi.restoreAllMocks();
    vi.resetModules();
  });

  it("exits before any launch when BRINDLE_NO_BROWSER is set, and only then", async () => {
    expect(browsersBlocked({})).toBe(false);
    vi.stubEnv("BRINDLE_NO_BROWSER", "1");
    const exit = vi.spyOn(process, "exit").mockImplementation(() => /** @type {never} */ (undefined));
    vi.spyOn(console, "error").mockImplementation(() => {});
    await import("./noBrowser.mjs");
    expect(exit).toHaveBeenCalledWith(1);
  });

  it("is the first import of every script that launches a browser, --channel and executablePath included", () => {
    const files = [
      ...readdirSync(here).filter((f) => f === "review-sheet-shots.mjs").map((f) => resolve(here, f)),
      ...readdirSync(resolve(here, "../shots")).filter((f) => f.endsWith("shots.mjs")).map((f) => resolve(here, "../shots", f)),
    ];
    expect(files.length).toBeGreaterThan(5);
    for (const file of files) {
      const first = readFileSync(file, "utf8").split("\n").find((l) => l.startsWith("import "));
      expect(first, file).toMatch(/noBrowser\.mjs";$/);
    }
  });
});
