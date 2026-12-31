/* Which keys and words the person's machine takes. The test setup (test/setup.ts) has the words and
   labels read as a Mac's, whatever jsdom says it is. */

/* Whether this is a Mac: its keys are ⌘'s, and the app calls it a Mac. */
export const onMac = () => typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

/* Whether a key press holds the machine's own command key: ⌘ on a Mac, where Ctrl+B and Ctrl+K move and delete text, else Ctrl. */
export const commandKey = (e: Pick<KeyboardEvent, "metaKey" | "ctrlKey">) => (onMac() ? e.metaKey && !e.ctrlKey : e.ctrlKey && !e.metaKey);

/* A shortcut's label, written as a Mac's: "⌘N" is "Ctrl+N" elsewhere, "⌘↵" is "Ctrl+Enter". ⌃ is Ctrl too. */
export const shortcut = (keys: string, mac = onMac()) => (mac ? keys : keys.replace(/[⌘⌃] ?/, "Ctrl+").replace("↵", "Enter"));

/* What to call this machine, after "this" or "This". */
export const machine = (mac = onMac()) => (mac ? "Mac" : "computer");

/* Where a model key is kept, after "Stored": the API doesn't say which store the engine uses. */
export const keyPlace = (mac = onMac()) => (mac ? "in your keychain" : "on this computer");
