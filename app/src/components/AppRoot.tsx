import { StrictMode, type ReactNode } from "react";
import { libraryTimingEnabled } from "../api/libraryTiming";

export function AppRoot({ children }: { children: ReactNode }) {
  // A capture measures one real mount, without development effect replay.
  return libraryTimingEnabled() ? children : <StrictMode>{children}</StrictMode>;
}
