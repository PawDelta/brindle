import { cleanup } from "@testing-library/react";
import { afterEach, beforeAll, vi } from "vitest";

// jsdom's platform is no Mac's. The app's words and shortcut labels read as a Mac's in every test; its keys
// (onMac) still follow navigator.platform.
vi.mock("../lib/platform", async (importOriginal) => {
  const real = await importOriginal<typeof import("../lib/platform")>();
  return {
    ...real,
    shortcut: (keys: string, mac = true) => real.shortcut(keys, mac),
    machine: (mac = true) => real.machine(mac),
    keyPlace: (mac = true) => real.keyPlace(mac),
  };
});

declare global {
  // Set at a test file's top level when the file is about what gets loaded without these.
  var skipLazyPreload: boolean | undefined;
}

// The app's React.lazy modules, loaded before a file's first test: otherwise whichever test first renders one
// compiles it inside a query's wait, and fails on a busy machine. A hook rather than an import, so that a test
// file's vi.mock calls still apply to what these pull in.
beforeAll(async () => {
  if (typeof document === "undefined" || globalThis.skipLazyPreload) return;
  await Promise.all([import("../screens/Session/Visuals/DocEditor"), import("../screens/Session/Visuals/DocPresence")]);
});

// The real one, kept before a test puts fake timers in its place.
const immediate = globalThis.setImmediate;

// React finishes some work after the update that asked for it. A test that ends before then leaves it to run
// once the file's page is gone, which fails the whole run ("window is not defined") on a slow machine.
afterEach(async () => {
  cleanup();
  await new Promise<void>((resolve) => { immediate(() => resolve()); });
});
