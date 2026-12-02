/* Zoom for the document readers (the plan reader, the Library's doc reader): the visuals reader's own
   zoom (frame.tsx: levels, ⌘+ ⌘− ⌘0, pinch and ⌘-wheel, the − % + control) over the document's body.
   Nothing here calls the daemon, so the same hook serves the app and the website's reader.

   The level is remembered per kind of reader for the session, so the next doc opens as the last one
   was left. Wrap the reader in `root` (it lays out as nothing) so keys and pinch inside it count. */

import { useEffect, useRef, type CSSProperties, type ReactNode } from "react";
import { ZoomControls, useZoom, zoomKey, zoomWheel } from "./frame";

export type DocZoomKind = "plan" | "library";
const remembered: Partial<Record<DocZoomKind, number>> = {};

export function useDocZoom(kind: DocZoomKind): {
  zoom: number;
  root: React.RefObject<HTMLDivElement | null>;
  controls: ReactNode;
  /* Scales the document body only; the bars and margin chrome stay at their size. */
  bodyStyle: CSSProperties | undefined;
} {
  const { zoom, step } = useZoom(remembered[kind]);
  useEffect(() => { remembered[kind] = zoom; }, [kind, zoom]);
  const root = useRef<HTMLDivElement>(null);
  useEffect(() => {
    // Keys count while focus is in the reader, or nowhere in particular (a reader just opened).
    const mine = (target: EventTarget | null) => !(target instanceof Node) || target === document.body || !!root.current?.contains(target);
    const key = (event: KeyboardEvent) => {
      const dir = zoomKey(event);
      if (!dir || !mine(event.target)) return;
      event.preventDefault();
      step(dir);
    };
    const wheel = (event: WheelEvent) => {
      const ask = zoomWheel(event);
      if (!ask) return;
      event.preventDefault();
      step(ask);
    };
    const element = root.current;
    window.addEventListener("keydown", key);
    element?.addEventListener("wheel", wheel, { passive: false });
    return () => {
      window.removeEventListener("keydown", key);
      element?.removeEventListener("wheel", wheel);
    };
  }, [step]);
  return { zoom, root, controls: <ZoomControls zoom={zoom} onZoom={step} />, bodyStyle: zoom === 1 ? undefined : { zoom } };
}
