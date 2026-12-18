/* When a screenshot scene may call itself ready (shots/preview.tsx, which runs on import and so keeps this
   apart for a test to drive). shots.mjs waits for html[data-ready]; a scene that has not reached the state it
   is named after must never set it, so the capture fails instead of saving the parent page. */

/* The element a scene's setup acts on; throws, naming what it was looking for, when the screen has moved on. */
export const need = <T,>(found: T | null | undefined, what: string): T => {
  if (found == null) throw new Error(`${what} not found`);
  return found;
};

/* Presses a button named by its text or, from "css:", a selector. */
export const press = (label: string) => {
  const button = label.startsWith("css:")
    ? document.querySelector<HTMLButtonElement>(label.slice(4))
    : [...document.querySelectorAll("button")].find((b) => b.textContent?.trim() === label);
  need(button, `button "${label}"`).click();
};

/* A scene's setup: the button that opens its flow, what it does once that is on screen, and the screen it must
   then show (a throw when it does not: a target that exists but did nothing leaves the parent page). */
export type Step = { open?: string; then?: () => void; shows?: () => void };

type Root = { dataset: Record<string, string | undefined> };
type Fail = (scene: string, e: unknown) => void;

/* Runs the scene's check of its resulting screen, then marks the page ready: not when the check throws, and not
   when a page error has been recorded (data-setup-error). `fail` is told why. */
export function markReady(scene: string, shows: (() => void) | undefined, root: Root, fail: Fail): void {
  try {
    shows?.();
  } catch (e) {
    fail(scene, e);
    return;
  }
  if (!root.dataset.setupError) root.dataset.ready = "1";
}

/* The whole sequence of a scene, in its three beats: press what opens its flow; once that is on screen, do
   the rest; then check the screen and mark it ready. A beat that throws fails the scene and stops the rest.
   `later` is setTimeout in the page (a test runs the beats at once). */
export function runScene(scene: string, step: Step, root: Root, fail: Fail, later: (run: () => void, ms: number) => void = (run) => run()): void {
  later(() => {
    try {
      if (step.open) press(step.open);
    } catch (e) {
      return fail(scene, e);
    }
    later(() => {
      try {
        step.then?.();
      } catch (e) {
        return fail(scene, e);
      }
      later(() => markReady(scene, step.shows, root, fail), 600);
    }, 200);
  }, 1200);
}
