import { createContext } from "react";

/* False inside a page kept mounted under another (App's page stack): nothing in it has been seen, so
   nothing is marked read there. */
export const PageOnTop = createContext(true);

/* Whether the person has this window in front of them: shown and focused. True where there is no
   document to ask. */
export const inFront = () => typeof document === "undefined"
  || (document.visibilityState !== "hidden" && (typeof document.hasFocus !== "function" || document.hasFocus()));
