/* Whether the person has this window in front of them: shown and focused. True where there is no
   document to ask. */
export const inFront = () => typeof document === "undefined"
  || (document.visibilityState !== "hidden" && (typeof document.hasFocus !== "function" || document.hasFocus()));
