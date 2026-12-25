import { beforeAll } from "vitest";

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
