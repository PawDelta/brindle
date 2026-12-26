import { createContext, useContext } from "react";
import type { Note } from "./api/client";

/* What a start or a resume that went through warned of (a file that couldn't be saved): the shell says it over
   whatever page is shown, as the one it was asked from may be gone by then. Outside the shell, nothing. */
export const WarnContext = createContext<(notes: Note[]) => void>(() => undefined);
export const useWarn = () => useContext(WarnContext);

/* Called as something slow begins (a session's start, a resume); the answer says whether the person is still
   on the page they began it from. What it opens when it ends opens only then: it never takes them off a page
   they have gone to meanwhile. Outside the app's shell (a screen alone) nobody goes anywhere. */
export const StayContext = createContext<() => () => boolean>(() => () => true);
export const useStay = () => useContext(StayContext);
