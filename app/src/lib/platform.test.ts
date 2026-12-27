import { afterEach, expect, it, vi } from "vitest";

// The real defaults: the test setup has them read as a Mac's.
const { onMac, shortcut } = await vi.importActual<typeof import("./platform")>("./platform");

afterEach(() => vi.unstubAllGlobals());

it.each([
  { platform: "MacIntel", mac: true, keys: ["⌘N", "⌘↵", "⌘ ↵", "⌃`"] },
  { platform: "Win32", mac: false, keys: ["Ctrl+N", "Ctrl+Enter", "Ctrl+Enter", "Ctrl+`"] },
])("$platform: its shortcut labels", ({ platform, mac, keys }) => {
  vi.stubGlobal("navigator", { platform });
  expect(onMac()).toBe(mac);
  expect(["⌘N", "⌘↵", "⌘ ↵", "⌃`"].map((k) => shortcut(k))).toEqual(keys);
});
