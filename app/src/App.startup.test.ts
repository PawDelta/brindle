import { expect, it, vi } from "vitest";

vi.mock("loro-crdt", () => {
  throw new Error("The browser's Loro module blocks on a synchronous WASM load");
});

// The shared setup's preload would load the engine itself.
globalThis.skipLazyPreload = true;

it("loads the app shell without evaluating the live document engine", async () => {
  await expect(import("./App")).resolves.toHaveProperty("default");
});
