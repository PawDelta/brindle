/* When a screenshot scene may call itself ready (shots/preview.tsx, which runs on import and so keeps this
   apart for a test to drive). shots.mjs waits for html[data-ready]; a scene that has not reached the state it
   is named after must never set it, so the capture fails instead of saving the parent page. */

/* The element a scene's setup acts on; throws, naming what it was looking for, when the screen has moved on. */
export const need = <T,>(found: T | null | undefined, what: string): T => {
  if (found == null) throw new Error(`${what} not found`);
  return found;
};

/* Runs the scene's check of its resulting screen, then marks the page ready: not when the check throws (a
   target that exists but did nothing: disabled, or its handler gone), and not when a page error has been
   recorded (data-setup-error). `fail` is told why. */
export function markReady(scene: string, shows: (() => void) | undefined, root: { dataset: Record<string, string | undefined> }, fail: (scene: string, e: unknown) => void): void {
  try {
    shows?.();
  } catch (e) {
    fail(scene, e);
    return;
  }
  if (!root.dataset.setupError) root.dataset.ready = "1";
}
