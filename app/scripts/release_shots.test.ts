// @vitest-environment node
import { basename } from "node:path";
import { describe, expect, it } from "vitest";
import { runPass, unknownGroups } from "../shots/releaseShotsRun.mjs";

/* A browser that takes no pictures: its pages run the scene as given, and `events` records what the driver did. */
function fakes(events: string[]) {
  const page = {
    on: () => {},
    evaluate: async () => {},
    goto: async () => {},
    waitForSelector: async () => {},
    screenshot: async ({ path }: { path: string }) => void events.push(`shot ${basename(path)}`),
  };
  const browser = { newContext: async () => ({ newPage: async () => page, close: async () => {} }), close: async () => void events.push("browser closed") };
  const server = { close: async () => void events.push("server closed") };
  return { browser, server };
}

describe("release-shots driver", () => {
  it("exits nonzero when a scene fails, after the other scenes ran and everything closed", async () => {
    const events: string[] = [];
    const { browser, server } = fakes(events);
    const groups = {
      broken: [["doc=spine", async () => { throw new Error("no such button\nline two"); }]],
      fine: [["doc=spine", async (_page: unknown, snap: (name: string) => Promise<void>) => snap("ok")]],
    };
    const logs: string[] = [];
    const code = await runPass({ groups, only: null, browser, server, base: "http://x", out: "/out", log: (l: string) => logs.push(l) });
    expect(code).toBe(1);
    expect(events).toContain("shot ok-dark.png");
    expect(events.at(-2)).toBe("browser closed");
    expect(events.at(-1)).toBe("server closed");
    expect(logs.join("\n")).toContain("PROBLEMS\nbroken doc=spine light: no such button");
  });

  it("exits zero when every scene passes", async () => {
    const events: string[] = [];
    const { browser, server } = fakes(events);
    const groups = { fine: [["doc=spine", async () => {}]] };
    expect(await runPass({ groups, only: ["fine"], browser, server, base: "http://x", out: "/out", log: () => {} })).toBe(0);
  });

  it("rejects groups the registry lacks, including inherited object names", () => {
    const groups = { zoom: [], bars: [] };
    expect(unknownGroups(["zoom", "nope", "constructor", "__proto__"], groups)).toEqual(["nope", "constructor", "__proto__"]);
    expect(unknownGroups(null, groups)).toEqual([]);
  });
});
