import { createContext, useContext } from "react";

/* Called as something slow begins (a session's start, a resume); the answer says whether the person is still
   on the page they began it from. What it opens when it ends opens only then: it never takes them off a page
   they have gone to meanwhile. Outside the app's shell (a screen alone) nobody goes anywhere. */
export const StayContext = createContext<() => () => boolean>(() => () => true);
export const useStay = () => useContext(StayContext);
