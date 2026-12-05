import { expect, it, vi } from "vitest";

vi.mock("loro-crdt", () => {
  throw new Error("The browser's Loro module blocks on a synchronous WASM load");
});

it("loads the app shell without evaluating the live document engine", async () => {
  await expect(import("./App")).resolves.toHaveProperty("default");
});
