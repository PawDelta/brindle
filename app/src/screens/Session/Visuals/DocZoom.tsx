/* Zoom for the document readers (the plan reader, the Library's doc reader): the visuals reader's own
   zoom (frame.tsx: levels, ⌘+ ⌘− ⌘0, pinch and ⌘-wheel, the − % + control) over the document's body.
   Nothing here calls the daemon, so the same hook serves the app and the website's reader.

   The level is remembered per kind of reader for the session, so the next doc opens as the last one
   was left. Spread `rootProps` on the reader's outer element: keys count only while focus is inside it
   (a click anywhere in the reader puts it there), as in the visuals reader. Focus elsewhere leaves
   ⌘+ ⌘− ⌘0 to the page (the browser's own zoom, on the website). */

import { useEffect, useRef, type CSSProperties, type KeyboardEvent, type ReactNode, type RefObject } from "react";
import { ZoomControls, useZoom, zoomKey, zoomWheel } from "./frame";

export type DocZoomKind = "plan" | "library";
const remembered: Partial<Record<DocZoomKind, number>> = {};

export function useDocZoom(kind: DocZoomKind): {
  zoom: number;
  rootProps: { ref: RefObject<HTMLDivElement | null>; tabIndex: number; onKeyDown(event: KeyboardEvent): void };
  controls: ReactNode;
  /* Scales the document body only; the bars and margin chrome stay at their size. */
  bodyStyle: CSSProperties | undefined;
} {
  const { zoom, step } = useZoom(remembered[kind]);
  useEffect(() => { remembered[kind] = zoom; }, [kind, zoom]);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // Pinch and ⌘-scroll over the reader (React's onWheel is passive, so a native listener).
    const element = root.current;
    if (!element) return;
    const wheel = (event: WheelEvent) => {
      const ask = zoomWheel(event);
      if (!ask) return;
      event.preventDefault();
      step(ask);
    };
    element.addEventListener("wheel", wheel, { passive: false });
    return () => element.removeEventListener("wheel", wheel);
  }, [step]);
  const onKeyDown = (event: KeyboardEvent) => {
    const dir = zoomKey(event.nativeEvent);
    if (!dir) return;
    event.preventDefault();
    step(dir);
  };
  return { zoom, rootProps: { ref: root, tabIndex: -1, onKeyDown }, controls: <ZoomControls zoom={zoom} onZoom={step} />, bodyStyle: zoom === 1 ? undefined : { zoom, "--doc-zoom": zoom } as CSSProperties };
}
