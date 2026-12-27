import { useRef, type RefObject } from "react";
import { useTopEffect } from "../lib/inFront";

/* How every menu, popover and panel in Media goes away: a click outside it, or Escape. Focus goes back to what opened
   it (a ref that is a button or field itself, else the one with aria-expanded inside it), unless the person clicked on
   to something else that takes focus. The click, not the press, closes: a panel in the page's flow would otherwise
   move the very button being pressed out from under the pointer. */

export type Dismissal = "escape" | "outside";

/* What is open, newest last: Escape closes one thing at a time. */
const stack: object[] = [];

/* True while focus is being handed back after a dismissal, so a field that opens on focus can stay closed. */
let handingBack = false;
export const isHandingFocusBack = () => handingBack;
function handBack(to: HTMLElement | null | undefined) {
  handingBack = true;
  to?.focus();    // its focus handlers run before this returns
  handingBack = false;
}

type Dismiss = (how: Dismissal) => void;

export function useDismiss(open: boolean, dismissal: Dismiss | {
  close(how: Dismissal): false | void;
  beforeOutsideClick: boolean;
}, ...inside: RefObject<HTMLElement | null>[]) {
  const close = typeof dismissal === "function" ? dismissal : dismissal.close;
  const beforeOutsideClick = typeof dismissal !== "function" && dismissal.beforeOutsideClick;
  const latest = useRef<{ close(how: Dismissal): false | void; inside: typeof inside }>({ close, inside });
  latest.current = { close, inside };
  useTopEffect(() => {
    if (!open) return;
    const me = {};
    stack.push(me);
    const within = (node: Node | null) => latest.current.inside.some((r) => r.current?.contains(node));
    const opener = () => latest.current.inside
      .map((r) => (r.current?.matches("button, input") ? r.current : r.current?.querySelector<HTMLElement>("[aria-expanded]")))
      .find(Boolean);
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || stack[stack.length - 1] !== me) return;
      e.preventDefault();
      // stopped here, so a sheet underneath does not close with it
      e.stopImmediatePropagation();
      latest.current.close("escape");
      handBack(opener());
    };
    // a drag that starts inside and ends outside is not a click outside
    let startedInside = false;
    const onDown = (e: Event) => { startedInside = within(e.target as Node); };
    const onClick = (e: Event) => {
      const dragged = startedInside;
      startedInside = false;
      if (dragged || within(e.target as Node)) return;
      const button = opener();
      const at = document.activeElement;
      const nowhere = !at || at === document.body || within(at);
      if (latest.current.close("outside") === false && beforeOutsideClick) {
        e.preventDefault();
        e.stopImmediatePropagation();
        return;
      }
      if (nowhere) handBack(button);
    };
    document.addEventListener("keydown", onKey, true);
    // A nested picker can keep its value before a containing panel handles the same click.
    const pointerTarget = beforeOutsideClick ? window : document;
    pointerTarget.addEventListener("mousedown", onDown, true);
    pointerTarget.addEventListener("click", onClick, true);
    return () => {
      stack.splice(stack.indexOf(me), 1);
      document.removeEventListener("keydown", onKey, true);
      pointerTarget.removeEventListener("mousedown", onDown, true);
      pointerTarget.removeEventListener("click", onClick, true);
    };
  }, [open, beforeOutsideClick]);
}
