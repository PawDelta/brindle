import { afterEach, expect, it, vi } from "vitest";

// The real defaults: the test setup has them read as a Mac's.
const { keyPlace, machine, onMac, shortcut } = await vi.importActual<typeof import("./platform")>("./platform");

afterEach(() => vi.unstubAllGlobals());

it.each([
  { platform: "MacIntel", mac: true, keys: ["⌘N", "⌘↵", "⌘ ↵", "⌃`"], name: "Mac", kept: "in your keychain" },
  { platform: "Win32", mac: false, keys: ["Ctrl+N", "Ctrl+Enter", "Ctrl+Enter", "Ctrl+`"], name: "computer", kept: "on this computer" },
])("$platform: its shortcut labels and words", ({ platform, mac, keys, name, kept }) => {
  vi.stubGlobal("navigator", { platform });
  expect(onMac()).toBe(mac);
  expect(["⌘N", "⌘↵", "⌘ ↵", "⌃`"].map((k) => shortcut(k))).toEqual(keys);
  expect([machine(), keyPlace()]).toEqual([name, kept]);
});
