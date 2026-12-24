import { useEffect, useRef } from "react";

/* Leaving the editor with changes that are not saved. The open editor registers itself here while it holds such
   changes; the shell asks before it navigates away, and the editor answers with its own prompt ("Save your changes?").
   Nothing is registered when nothing is unsaved, so `confirmLeave` is then a plain yes. */

type Guard = () => Promise<boolean>;

let active: Guard | null = null;

/* Asks the open editor whether the person may leave. True: go ahead. */
export function confirmLeave(): Promise<boolean> {
  return active ? active() : Promise.resolve(true);
}

export function hasUnsaved(): boolean {
  return active !== null;
}

/* While `dirty`, the shell's navigation and the window's close ask `ask` first. */
export function useUnsavedGuard(dirty: boolean, ask: Guard): void {
  const latest = useRef(ask);
  latest.current = ask;
  useEffect(() => {
    if (!dirty) return;
    const guard: Guard = () => latest.current();
    active = guard;
    const warn = (e: BeforeUnloadEvent) => { e.preventDefault(); };
    window.addEventListener("beforeunload", warn);
    return () => {
      window.removeEventListener("beforeunload", warn);
      if (active === guard) active = null;
    };
  }, [dirty]);
}
