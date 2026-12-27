/* A plan's diagram full-window (PlanReader.tsx opens it from the figure, DocDiagram.tsx), as a visual
   opens in its reader: Back or Esc returns to the plan where it was. It has its own zoom (frame.tsx's,
   with the same keys, pinch and controls) and is panned by dragging.

   Clicking a mermaid node or edge starts a comment pinned to it; a click anywhere else in the drawing
   starts one pinned to that point, in the drawing's viewBox units. The comment is begun through the
   reader's own comment flow, and written in the viewer's rail, beside the figure's other comments.
   Pinned comments show as numbered markers that stay on their spot at any zoom; hovering one lights
   its comment in the rail. */

import { useEffect, useLayoutEffect, useRef, type MouseEvent, type PointerEvent, type ReactNode } from "react";
import { useTopEffect } from "../../../lib/inFront";
import type { PlanSectionDTO } from "../../../api/schema";
import type { PlanAnchor } from "../../../api/client";
import { useEscapeOwner } from "../../../escape";
import { BackButton } from "./chrome";
import { PinLayer, nodeAt, useDrawing, useDrawingGeometry, viewBoxOf, type DiagramPin } from "./DocDiagram";
import { ZoomControls, useZoom, zoomKey, zoomWheel } from "./frame";

/* A press that moves further than this is a pan, not a click. */
const DRAG = 4;
const round = (n: number) => Math.round(n * 100) / 100;

export function DiagramViewer({ section, figure, pins, onClose, onComment, active, onPinHover, onPinShow, rail }: {
  section: PlanSectionDTO;
  figure: number;
  pins: DiagramPin[];
  onClose(): void;
  /* Begin a comment on part of the drawing; absent where this person can't comment. */
  onComment?(anchor: Extract<PlanAnchor, { kind: "diagram" }>): void;
  /* The thread lit in the rail (hovered or followed). */
  active?: number | null;
  onPinHover?(id: number | null): void;
  onPinShow?(id: number): void;
  /* The figure's comments, and the one being written. */
  rail?: ReactNode;
}) {
  const { node, width } = useDrawing(section);
  const { zoom, anchor, step } = useZoom();
  const drawingRef = useRef<HTMLDivElement>(null);
  const { box, spots } = useDrawingGeometry(drawingRef, pins);
  const stageWidth = width ? (zoom === 1 ? width : `calc(${width} * ${zoom})`) : box ? `${box.w * zoom}px` : undefined;
  const pane = useRef<HTMLDivElement>(null);
  const root = useRef<HTMLDivElement>(null);
  const close = useRef(onClose);
  close.current = onClose;

  // Esc closes the viewer before the plan's own Esc (Back) sees it: a capture listener on the window
  // runs first. In a field Esc is the field's (a mention list, then letting go of the field).
  useEscapeOwner();
  useTopEffect(() => {
    const esc = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (e.target instanceof HTMLElement && e.target.closest("input, textarea, [contenteditable=true]")) return;
      e.preventDefault();
      e.stopPropagation();
      close.current();
    };
    window.addEventListener("keydown", esc, true);
    return () => window.removeEventListener("keydown", esc, true);
  }, []);
  useEffect(() => { root.current?.focus({ preventScroll: true }); }, []);

  // Pinch and ⌘-scroll zoom around the pointer (React's onWheel is passive, so a native listener).
  useEffect(() => {
    const el = pane.current;
    if (!el) return;
    const wheel = (event: WheelEvent) => {
      const ask = zoomWheel(event);
      if (!ask) return;
      // The plan's own zoom (DocZoom.tsx) listens on the reader around this one.
      event.preventDefault();
      event.stopPropagation();
      const at = el.getBoundingClientRect();
      step({ ...ask, x: event.clientX - at.left, y: event.clientY - at.top });
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => el.removeEventListener("wheel", wheel);
  }, [step]);
  // After a zoom made around a point, scroll so that point is under the pointer again.
  useLayoutEffect(() => {
    const el = pane.current;
    if (!el || !anchor) return;
    el.scrollLeft = (el.scrollLeft + anchor.x) / anchor.ratio - anchor.x;
    el.scrollTop = (el.scrollTop + anchor.y) / anchor.ratio - anchor.y;
  }, [anchor]);

  // Drag to pan. The click that ends a drag drops no pin.
  const drag = useRef<{ x: number; y: number; left: number; top: number; moved: boolean } | null>(null);
  const panned = useRef(false);
  const down = (e: PointerEvent) => {
    if (e.button !== 0 || !pane.current) return;
    drag.current = { x: e.clientX, y: e.clientY, left: pane.current.scrollLeft, top: pane.current.scrollTop, moved: false };
    panned.current = false;
  };
  const move = (e: PointerEvent) => {
    const d = drag.current;
    if (!d || !pane.current) return;
    const [dx, dy] = [e.clientX - d.x, e.clientY - d.y];
    if (!d.moved && Math.hypot(dx, dy) < DRAG) return;
    if (!d.moved) pane.current.setPointerCapture?.(e.pointerId);
    d.moved = true;
    pane.current.scrollLeft = d.left - dx;
    pane.current.scrollTop = d.top - dy;
  };
  const up = () => {
    panned.current = !!drag.current?.moved;
    drag.current = null;
  };

  const pin = (e: MouseEvent) => {
    if (panned.current) { panned.current = false; return; }
    const svg = drawingRef.current?.querySelector("svg");
    if (!onComment || !svg || !(e.target instanceof Element) || !svg.contains(e.target)) return;
    const part = section.kind === "mermaid" ? nodeAt(e.target, svg) : null;
    if (part) return onComment({ kind: "diagram", section: section.id, node: part });
    const rect = svg.getBoundingClientRect();
    // The SVG can receive a click before the geometry observer updates React.
    const viewBox = viewBoxOf(svg);
    if (!viewBox || rect.width <= 0 || rect.height <= 0) return;
    onComment({ kind: "diagram", section: section.id, point: {
      x: round(viewBox.x + ((e.clientX - rect.left) / rect.width) * viewBox.w),
      y: round(viewBox.y + ((e.clientY - rect.top) / rect.height) * viewBox.h),
    } });
  };

  const title = `Figure ${figure}${section.caption ? ` · ${section.caption}` : ""}`;
  return (
    <div ref={root} tabIndex={-1} role="dialog" aria-modal="true" aria-label={title} data-testid="diagram-viewer" data-zoom={zoom}
      className="fixed inset-0 z-40 flex flex-col bg-canvas outline-none"
      onKeyDown={(e) => {
        const dir = zoomKey(e.nativeEvent);
        if (!dir) return;
        e.preventDefault();
        e.stopPropagation();
        step(dir);
      }}>
      <header className="flex flex-wrap items-center gap-x-2 gap-y-1 border-b border-line px-s2 py-1.5">
        <BackButton onBack={onClose} />
        <span className="mx-1 h-5 w-px bg-line" aria-hidden />
        <h2 className="min-w-0 flex-1 truncate text-[15px] font-semibold tracking-[-0.01em]">{title}</h2>
        {onComment && <span className="text-xs text-ink-3">Click a node or a spot to comment on it</span>}
        <ZoomControls zoom={zoom} onZoom={step} />
      </header>
      <div className="flex min-h-0 flex-1">
        <div ref={pane} className={`min-h-0 min-w-0 flex-1 overflow-auto p-s3 cursor-grab active:cursor-grabbing`} data-testid="diagram-viewer-pane"
          onPointerDown={down} onPointerMove={move} onPointerUp={up} onPointerCancel={up}>
          {/* Markers are placed in shares of the drawing, independent of its display width. */}
          <div className="relative mx-auto select-none" data-testid="diagram-viewer-stage" style={{ width: stageWidth }} onClick={pin}>
            <div ref={drawingRef} className={`[&>*]:w-full! [&_svg]:block [&_svg]:h-auto! [&_svg]:w-full! [&_svg]:max-w-none! ${section.kind === "mermaid" && onComment ? "[&_.edgeLabel]:cursor-pointer [&_.node]:cursor-pointer" : ""}`}>
              {node ?? <pre className="whitespace-pre-wrap font-mono text-[12.5px] text-ink-2">{section.markdown}</pre>}
            </div>
            <PinLayer spots={spots} active={active} onHover={onPinHover} onShow={onPinShow} />
          </div>
        </div>
        {rail && <aside aria-label="Comments on this figure" className="w-[320px] shrink-0 overflow-y-auto border-l border-line bg-canvas-2 font-sans text-[12.5px]" data-testid="diagram-viewer-rail">{rail}</aside>}
      </div>
    </div>
  );
}
