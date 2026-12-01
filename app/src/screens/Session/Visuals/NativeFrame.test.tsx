import { act, cleanup, render, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { NativeFrame, closeParkedVisuals } from "./NativeFrame";
// The page's side of the bridge, the very file the prelude embeds (visual_scheme.rs).
import bridgeScript from "../../../../src-tauri/src/visual_bridge.js?raw";

const native = vi.hoisted(() => ({ invoke: vi.fn() }));
vi.mock("@tauri-apps/api/core", async (original) => ({ ...await original<typeof import("@tauri-apps/api/core")>(), isTauri: () => true, invoke: native.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn(async () => () => {}) }));

afterEach(() => { cleanup(); closeParkedVisuals(); native.invoke.mockReset(); vi.unstubAllGlobals(); document.body.innerHTML = ""; });

const MAX = 2 * 1024 * 1024;

/* The bridge in a page, posting through a fetch that behaves as WebKit's: a keepalive request
   over 64 KiB is refused ("Load failed"). What reached the shell, by message type. */
function page(refused?: string) {
  const posted: { type: string; attempt: number; size: number }[] = [];
  const fetch = vi.fn(async (_url: string, init: { keepalive: boolean; body: string }) => {
    const { type, attempt } = JSON.parse(init.body) as { type: string; attempt: number };
    if (type === refused || (init.keepalive && init.body.length > 64 * 1024)) throw new TypeError("Load failed");
    posted.push({ type, attempt, size: init.body.length });
  });
  new Function("window", "document", "fetch", `return (${bridgeScript.trim()})("brindle-visual://localhost/v_1/r1/message", ${MAX})`)(window, document, fetch);
  const ask = async () => {
    window.dispatchEvent(new MessageEvent("message", { data: { type: "brindle.snapshot.request", attempt: 7 }, origin: "brindle://host" }));
    await act(async () => {});
  };
  return { posted, ask };
}

it("posts a big page's snapshot whole, and says so when one can't go", async () => {
  // The owner's page: about 730 KB of inline images, far over a keepalive request's 64 KiB.
  document.body.innerHTML = `<img src="data:image/jpeg;base64,${"A".repeat(730 * 1024)}">`;
  const big = page();
  await big.ask();
  // Each answer carries the ask's attempt.
  expect(big.posted).toEqual([{ type: "brindle.snapshot", attempt: 7, size: expect.any(Number) }]);
  expect(big.posted[0].size).toBeGreaterThan(730 * 1024);

  // Over what the shell takes, or a post that fails: the host hears the snapshot can't come.
  document.body.innerHTML = `<p>${"A".repeat(MAX)}</p>`;
  const huge = page();
  await huge.ask();
  expect(huge.posted.map((m) => [m.type, m.attempt])).toEqual([["brindle.snapshot.failed", 7]]);
  document.body.innerHTML = "<p>small</p>";
  const refused = page("brindle.snapshot");
  await refused.ask();
  expect(refused.posted.map((m) => [m.type, m.attempt])).toEqual([["brindle.snapshot.failed", 7]]);
});

it("tells the reader the snapshot failed when the shell can't ask the page", async () => {
  vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
  vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
  native.invoke.mockImplementation(async (command: string) => {
    if (command === "visual_open") return "visual:v_1:r1";
    if (command === "visual_snapshot") throw new Error("visual:v_1:r1 is not an open visual");
  });
  const got: unknown[] = [];
  const source = { kind: "session", id: "v_1", rev: 1 } as const;
  const view = render(<NativeFrame source={source} title="Chart" onMessage={(data) => got.push(data)} />);
  await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", expect.anything()));
  view.rerender(<NativeFrame source={source} title="Chart" onMessage={(data) => got.push(data)} snapshotRequest={1} />);
  await waitFor(() => expect(got).toEqual([{ type: "brindle.snapshot.failed", attempt: 1 }]));
});
