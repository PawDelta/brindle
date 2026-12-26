import { cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

// The real one, kept before a test puts fake timers in its place.
const immediate = globalThis.setImmediate;

// React finishes some work after the update that asked for it. A test that ends before then leaves it to run
// once the file's page is gone, which fails the whole run ("window is not defined") on a slow machine.
afterEach(async () => {
  cleanup();
  await new Promise<void>((resolve) => { immediate(() => resolve()); });
});
