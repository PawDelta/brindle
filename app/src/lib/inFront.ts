import { createContext, useContext, useEffect, type DependencyList, type EffectCallback } from "react";

/* False inside a page kept mounted under another (App's page stack): nothing in it has been seen, so
   nothing is marked read there, and no key is meant for it. */
export const PageOnTop = createContext(true);

/* An effect that holds only while its page is on top: cleaned up when covered, run again on the way back.
   A page's listeners on window or document go in one. */
export function useTopEffect(effect: EffectCallback, deps?: DependencyList): void {
  const onTop = useContext(PageOnTop);
  useEffect(() => (onTop ? effect() : undefined), deps && [...deps, onTop]);
}

/* Whether the person has this window in front of them: shown and focused. True where there is no
   document to ask. */
export const inFront = () => typeof document === "undefined"
  || (document.visibilityState !== "hidden" && (typeof document.hasFocus !== "function" || document.hasFocus()));
