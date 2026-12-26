/* A design doc's diagram section (PlanReader.tsx). An SVG is drawn in the page, so it takes the
   theme's ink: its source is parsed and rebuilt as React elements (never set as HTML), keeping
   only drawing elements and attributes, the same rule the engine holds the supervisor's SVG to
   (brindle/plan_docs.py), and a reference may only name something in the drawing itself. Its ids
   are prefixed with the section's, so two diagrams can't name each other's parts. A mermaid
   section is drawn by mermaid (loaded on first use, in strict mode, with HTML labels off) in the
   app's light or dark tokens; if it can't be drawn, its source is shown as written. */

import { createElement, isValidElement, useEffect,useLayoutEffect, useMemo, useRef, useState, type CSSProperties, type ReactNode, type RefObject } from "react";
import type { PlanSectionDTO } from "../../../api/schema";
import { useAppTheme } from "../../../components/useAppTheme";
import { button } from "../../../components/ui";
import { save } from "../../Knowledge/ExportMenu";
import { diagramSvg, pictureDiagram, type ExportFooter } from "./planPicture";

const ELEMENTS = new Set(["svg", "g", "defs", "title", "desc", "symbol", "use", "path", "rect", "circle", "ellipse", "line", "polyline", "polygon",
  "text", "tspan", "textPath", "marker", "linearGradient", "radialGradient", "stop", "clipPath", "mask", "pattern"]);
const camel = (name: string) => (/^(aria|data)-/.test(name) ? name : name.replace(/[-:]([a-z])/g, (_, c: string) => c.toUpperCase()));

/* A diagram is drawn at its own width (up to this many px), in CSS px, not as a share of the column:
   the plan's zoom is CSS `zoom` on the column, which scales px with the text but shrinks the column's
   layout width, so a diagram sized to the column would stay the same size on screen. One wider than the
   column scrolls inside its figure. */
const MAX_WIDTH = 720;
const drawnWidth = (natural: number) => `${Math.min(natural > 0 ? natural : MAX_WIDTH, MAX_WIDTH)}px`;
/* An svg section's viewBox is in its own units, not px, so a small one also fills the column (up to
   the same width): the width of the box holding it, a share of the column times the plan's zoom
   (DocZoom.tsx) so that it still grows. Not container units: WebKit resolves those without the zoom. */
const fillWidth = (natural: number) => (natural > 0 && natural < MAX_WIDTH
  ? `max(${drawnWidth(natural)}, min(${MAX_WIDTH}px, calc(100% * var(--doc-zoom, 1))))` : undefined);
const viewBoxWidth = (viewBox: string | null | undefined) => parseFloat((viewBox ?? "").trim().split(/[\s,]+/)[2] ?? "");

function build(el: Element, prefix: string, key: string, root = false): ReactNode {
  if (!ELEMENTS.has(el.localName)) return null;
  const props: Record<string, unknown> = { key };
  for (const { name, value } of [...el.attributes]) {
    const local = name.replace(/^xlink:/, "");
    if (/^on/i.test(local) || local === "style" || name.startsWith("xmlns") || (root && (local === "width" || local === "height"))) continue;
    if (local === "href") {
      if (value.trim().startsWith("#")) props.href = `#${prefix}${value.trim().slice(1)}`;
    } else if (local === "id") props.id = prefix + value;
    else if (local === "class") continue;
    else props[camel(local)] = value.replace(/url\(\s*(['"]?)#/g, `url($1#${prefix}`);
  }
  if (root) {
    // Sized by the drawing's own proportions, not by its width and height attributes or the column.
    const [w, h] = [el.getAttribute("width"), el.getAttribute("height")].map((v) => parseFloat(v ?? ""));
    if (!props.viewBox && w > 0 && h > 0) props.viewBox = `0 0 ${w} ${h}`;
    const natural = viewBoxWidth(props.viewBox as string | undefined);
    Object.assign(props, { role: "img", className: "block h-auto max-w-none shrink-0 fill-current text-ink-3", style: { width: fillWidth(natural) ? "100%" : drawnWidth(natural) } });
  }
  const kids = [...el.childNodes].map((node, i) => (node.nodeType === 3 ? node.textContent : node.nodeType === 1 ? build(node as Element, prefix, String(i)) : null));
  return createElement(el.localName, props, ...kids);
}

function drawing(source: string, prefix: string): ReactNode {
  try {
    const root = new DOMParser().parseFromString(source, "image/svg+xml").documentElement;
    return root.localName === "svg" ? build(root, prefix, "svg", true) : null;
  } catch {
    return null;
  }
}

/* mermaid is loaded the first time a doc has a mermaid section, and shared after that. */
type Mermaid = typeof import("mermaid").default;
let mermaidLoad: Promise<Mermaid> | null = null;
const loadMermaid = () => (mermaidLoad ??= import("mermaid").then((m) => m.default));
let drawings = 0;

/* The app's tokens, read from the page as it is showing now (light or dark). */
const token = (name: string) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
function mermaidTheme() {
  const surface = token("--surface-2");
  const ink = token("--ink");
  const line = token("--line-strong");
  return {
    background: token("--canvas"), mainBkg: surface, secondaryColor: surface, tertiaryColor: surface, clusterBkg: surface,
    primaryColor: surface, primaryTextColor: ink, primaryBorderColor: line, secondaryTextColor: ink, tertiaryTextColor: ink,
    lineColor: token("--ink-3"), textColor: ink, edgeLabelBackground: token("--canvas"), fontFamily: "inherit",
  };
}

/* A mermaid drawing: the svg mermaid makes (strict, so it carries no script or foreign content), or
   a failure, which the figure answers by showing the source. A new theme or source draws again. */
function MermaidDrawing({ source, onFail }: { source: string; onFail(): void }) {
  const theme = useAppTheme();
  const [svg, setSvg] = useState<string | null>(null);
  useEffect(() => {
    let current = true;
    setSvg(null);
    const draw = async () => {
      try {
        const mermaid = await loadMermaid();
        mermaid.initialize({ startOnLoad: false, securityLevel: "strict", suppressErrorRendering: true, htmlLabels: false, flowchart: { htmlLabels: false }, theme: "base", themeVariables: mermaidTheme() });
        const id = `doc-mermaid-${++drawings}`;
        try {
          const { svg: out } = await mermaid.render(id, source);
          if (current) setSvg(out);
        } catch (error) {
          // mermaid's temporary container is in the page body, not the figure: take it out if it's still there.
          document.getElementById(`d${id}`)?.remove();
          document.getElementById(id)?.remove();
          throw error;
        }
      } catch {
        if (current) onFail();
      }
    };
    void draw();
    return () => {
      current = false;
    };
    // The theme is a redraw trigger only; onFail is the parent's state setter.
  }, [source, theme]);
  if (svg === null) return <div aria-busy="true" className="h-24" />;
  // mermaid's svg carries its own inline max-width and a 100% width: the box is sized instead, in px.
  const natural = viewBoxWidth(/viewBox="([^"]*)"/.exec(svg)?.[1]) || parseFloat(/max-width:\s*([\d.]+)px/.exec(svg)?.[1] ?? "");
  return <div role="img" aria-label="Diagram" style={{ width: drawnWidth(natural) }} className="shrink-0 [&_svg]:h-auto! [&_svg]:w-full! [&_svg]:max-w-none!" dangerouslySetInnerHTML={{ __html: svg }} />;
}

/* Copy image, Download PNG and Download SVG, for the drawing the figure shows (svg or mermaid). The
   PNG is the reader's Export rasterizer (planPicture.ts) and the file is saved as Export saves one. */
function DiagramActions({ figure, name, footer, numberable, drawn }: { figure: RefObject<HTMLElement | null>; name: string; footer: ExportFooter;
  /* The drawing is on the page: until mermaid has drawn there is nothing to copy or save. */
  drawn: boolean;
  /* A mermaid drawing has boxes to number. */
  numberable: boolean }) {
  const [said, setSaid] = useState("");
  const [busy, setBusy] = useState(false);
  const [number, setNumber] = useState(false);
  // Every export names its source; the numbers are the reader's choice.
  const extra = { footer, number: numberable && number };
  const run = async (what: string, work: (svg: SVGSVGElement) => Promise<string>) => {
    const svg = figure.current?.querySelector("svg");
    if (!svg || busy) return;
    setBusy(true);
    try {
      setSaid(await work(svg as SVGSVGElement));
    } catch (e) {
      setSaid(`${what} failed: ${e instanceof Error ? e.message : String(e)}`);
    } finally {
      setBusy(false);
    }
  };
  const copy = () => run("Copy", async (svg) => {
    const write = navigator.clipboard?.write;
    if (!write || typeof ClipboardItem === "undefined") throw new Error("This window can't copy a picture.");
    // The picture is handed over as a promise so the click's permission to write isn't used up while it is drawn.
    await navigator.clipboard.write([new ClipboardItem({ "image/png": pictureDiagram(svg, 2, extra) })]);
    return "Copied the diagram as an image.";
  });
  const png = () => run("Download", async (svg) => {
    save(await pictureDiagram(svg, 2, extra), "image/png", `${name}.png`);
    return `Exported PNG to your download location: ${name}.png.`;
  });
  const file = () => run("Download", async (svg) => {
    save(diagramSvg(svg, extra), "image/svg+xml", `${name}.svg`);
    return `Exported SVG to your download location: ${name}.svg.`;
  });
  const cls = `${button} px-1.5 py-0 text-xs`;
  return (
    <span data-no-picture className="flex items-center gap-1" data-testid="diagram-actions">
      <button type="button" className={cls} disabled={busy || !drawn} onClick={() => void copy()}>Copy image</button>
      <button type="button" className={cls} disabled={busy || !drawn} onClick={() => void png()}>Download PNG</button>
      <button type="button" className={cls} disabled={busy || !drawn} onClick={() => void file()}>Download SVG</button>
      {numberable && (
        <label className="flex items-center gap-1 text-ink-3">
          <input type="checkbox" data-testid="diagram-number-boxes" checked={number} onChange={(e) => setNumber(e.target.checked)} />
          Number the boxes
        </label>
      )}
      {said && <span role="status" className="text-ink-3">{said}</span>}
    </span>
  );
}

const fileName = (section: PlanSectionDTO) => (section.caption || section.title || section.id).toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "diagram";

/* A section's drawing (svg or mermaid), or null when there is none to show: the figure then shows
   its source. `failed`: mermaid couldn't draw it. `width`: the box the drawing fills, else the box
   fits the drawing. */
export function useDrawing(section: PlanSectionDTO): { node: ReactNode; failed: boolean; width?: string } {
  const drawn = useMemo(() => (section.kind === "svg" ? drawing(section.markdown, `${section.id}-`) : null), [section.kind, section.markdown, section.id]);
  const [failed, setFailed] = useState(false);
  useEffect(() => setFailed(false), [section.markdown]);
  const node = section.kind === "mermaid" && !failed ? <MermaidDrawing source={section.markdown} onFail={() => setFailed(true)} /> : drawn;
  const width = isValidElement<{ viewBox?: string }>(drawn) ? fillWidth(viewBoxWidth(drawn.props.viewBox)) : undefined;
  return { node, failed, width };
}

/* A comment pinned to part of a diagram (an anchor's node or point, brindle/plan_docs.py), numbered as
   its thread is. `removed`: its node left the diagram; `changed`: the drawing under a point was edited. */
export interface DiagramPin {
  id: number;
  node?: string;
  point?: { x: number; y: number };
  removed?: boolean;
  changed?: boolean;
}

/* A drawing's viewBox (its own units), from the svg as drawn. */
export type ViewBox = { x: number; y: number; w: number; h: number };
export function viewBoxOf(svg: Element | null): ViewBox | null {
  if (!svg) return null;
  const [x, y, w, h] = (svg.getAttribute("viewBox") ?? "").trim().split(/[\s,]+/).map(Number);
  if ([x, y, w, h].every(Number.isFinite) && w > 0 && h > 0) return { x, y, w, h };
  const [width, height] = [svg.getAttribute("width"), svg.getAttribute("height")].map((v) => parseFloat(v ?? ""));
  return width > 0 && height > 0 ? { x: 0, y: 0, w: width, h: height } : null;
}

/* A mermaid node or edge id, as the engine takes one (plan_docs.NODE_ID). */
export const NODE_ID = /^[A-Za-z0-9_][A-Za-z0-9_.:-]{0,63}$/;

/* The mermaid node or edge a click landed on, if any: a node's group, an edge's path, or its label.
   mermaid marks each with its id (data-id); an older drawing only names a node in its element id. */
export function nodeAt(target: Element, svg: Element): string | null {
  const part = target.closest("g.node, [data-edge], .edgeLabel [data-id], .edgeLabel");
  if (!part || !svg.contains(part)) return null;
  const id = part.getAttribute("data-id") ?? part.querySelector("[data-id]")?.getAttribute("data-id")
    ?? /flowchart-(.+)-\d+$/.exec(part.id)?.[1] ?? null;
  // Mermaid can give a surviving item the ordinal of a deleted mindmap node or class note.
  if (part.classList.contains("mindmap-node") || (id && /^note\d+$/.test(id) && part.querySelector(".noteLabel"))) return null;
  return id && NODE_ID.test(id) ? id : null;
}

/* Where a node is drawn: its label for an edge (easier to see than its line), else the part itself. */
function nodeElement(svg: Element, node: string): Element | null {
  if (!NODE_ID.test(node)) return null;
  const all = [...svg.querySelectorAll(`[data-id="${node}"]`)];
  const shown = all.find((el) => el.closest(".edgeLabel")) ?? all[0];
  return shown ?? [...svg.querySelectorAll("g.node")].find((g) => /flowchart-(.+)-\d+$/.exec(g.id)?.[1] === node) ?? null;
}

/* Where each pin sits, as a share of the drawing's width and height (so the same at any size), or
   null for one that has no place (its node is gone, or the drawing isn't laid out). */
export type PinSpot = { pin: DiagramPin; at: { x: number; y: number } | null };
export function pinSpots(svg: Element | null, pins: DiagramPin[]): PinSpot[] {
  const box = viewBoxOf(svg);
  const rect = svg?.getBoundingClientRect();
  return pins.map((pin) => {
    if (pin.point) return { pin, at: box ? { x: (pin.point.x - box.x) / box.w, y: (pin.point.y - box.y) / box.h } : null };
    const part = svg && pin.node && !pin.removed && rect && rect.width > 0 && rect.height > 0 ? nodeElement(svg, pin.node) : null;
    const r = part?.getBoundingClientRect();
    if (!rect || !r || (!r.width && !r.height)) return { pin, at: null };
    return { pin, at: { x: (r.left + r.width / 2 - rect.left) / rect.width, y: (r.top + r.height / 2 - rect.top) / rect.height } };
  });
}

/* The drawing's viewBox and its pins' spots, measured again whenever the drawing in `holder`
   changes (mermaid draws later) or its box is resized. */
export function useDrawingGeometry(holder: RefObject<HTMLElement | null>, pins: DiagramPin[]): { drawn: boolean; box: ViewBox | null; spots: PinSpot[] } {
  const [geometry, setGeometry] = useState<{ drawn: boolean; box: ViewBox | null; spots: PinSpot[] }>({ drawn: false, box: null, spots: [] });
  const key = JSON.stringify(pins);
  // The holder mounts only when there is a drawing to hold (a broken one may be fixed by a later
  // revision), so it is looked for after every render.
  const [el, setEl] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => setEl(holder.current));
  useLayoutEffect(() => {
    if (!el) return;
    const measure = () => {
      const svg = el.querySelector("svg");
      const next = { drawn: svg !== null, box: viewBoxOf(svg), spots: pinSpots(svg, pins) };
      setGeometry((old) => (JSON.stringify(old) === JSON.stringify(next) ? old : next));
    };
    measure();
    const drawn = new MutationObserver(measure);
    drawn.observe(el, { childList: true, subtree: true });
    const sized = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    sized?.observe(el);
    return () => { drawn.disconnect(); sized?.disconnect(); };
    // `key` stands for the pins.
  }, [el, key]);
  return geometry;
}

const pinState = (pin: DiagramPin) => (pin.removed ? "removed" : pin.changed ? "changed" : "current");

/* The numbered markers over a drawing, placed in shares of its box so they stay on their spot at any
   zoom; a marker keeps its size. Pins with no place line up at the top left. */
export function PinLayer({ spots, small = false, active, onHover, onShow }: { spots: PinSpot[]; small?: boolean; active?: number | null;
  onHover?(id: number | null): void; onShow?(id: number): void }) {
  if (!spots.length) return null;
  const marker = ({ pin }: PinSpot, style?: CSSProperties) => {
    const state = pinState(pin);
    return (
      <button key={pin.id} type="button" data-pin={pin.id} data-state={state} data-active={active === pin.id || undefined} style={style}
        aria-label={`Comment ${pin.id}${state === "current" ? "" : ` (${state === "removed" ? "its node is no longer in the diagram" : "the drawing changed since"})`}`}
        className={`pointer-events-auto flex items-center justify-center rounded-full font-sans font-semibold leading-none shadow ${small ? "size-4 text-[9px]" : "size-6 text-[11px]"}
          ${state === "current" ? "bg-ink text-canvas" : "border border-dashed border-line-strong bg-canvas text-ink"} ${state === "removed" ? "line-through opacity-70" : ""}
          ${active === pin.id ? "ring-2 ring-ink-2 ring-offset-1 ring-offset-canvas" : ""} ${style ? "absolute -translate-x-1/2 -translate-y-1/2" : ""}`}
        onMouseEnter={() => onHover?.(pin.id)} onMouseLeave={() => onHover?.(null)} onFocus={() => onHover?.(pin.id)} onBlur={() => onHover?.(null)}
        onPointerDown={(e) => e.stopPropagation()} onClick={(e) => { e.stopPropagation(); onShow?.(pin.id); }}>
        {pin.id}
      </button>
    );
  };
  const placed = spots.filter((s) => s.at);
  const loose = spots.filter((s) => !s.at);
  return (
    <div data-no-picture className="pointer-events-none absolute inset-0" data-testid="diagram-pins">
      {placed.map((s) => marker(s, { left: `${s.at!.x * 100}%`, top: `${s.at!.y * 100}%` }))}
      {loose.length > 0 && <div className="absolute left-1 top-1 flex gap-1">{loose.map((s) => marker(s))}</div>}
    </div>
  );
}

export function Diagram({ section, figure, source, children, pins = [], onOpen, activePin, onPinHover, onPinShow }: { section: PlanSectionDTO; figure: number; children?: ReactNode;
  /* The plan the figure is in, named in the footer of every export of it. */
  source: { title: string; rev: number };
  /* Comments pinned to parts of it, drawn as small markers. */
  pins?: DiagramPin[];
  /* Open the drawing full-window (DiagramViewer.tsx). */
  onOpen?(): void;
  activePin?: number | null;
  onPinHover?(id: number | null): void;
  onPinShow?(id: number): void;
}) {
  const { node, failed, width } = useDrawing(section);
  const frame = useRef<HTMLElement>(null);
  const drawingRef = useRef<HTMLDivElement>(null);
  const { drawn, spots } = useDrawingGeometry(drawingRef, pins);
  // A click opens the drawing full-window, unless it ended a highlight (that offers Comment instead).
  const open = onOpen && node ? () => { if (window.getSelection()?.isCollapsed !== false) onOpen(); } : undefined;
  return (
    <figure ref={frame} className="m-0 grid gap-2" data-diagram={section.id}>
      {node ? (
        <div data-diagram-scroll style={{ overflowX: "auto" }}>
          <div className={`relative ${width ? "" : "w-fit"} ${open ? "cursor-zoom-in" : ""}`} style={width ? { width } : undefined} onClick={open} title={open ? "Open full window" : undefined}>
            <div ref={drawingRef} className="[&_svg]:block">{node}</div>
            <PinLayer spots={spots} small active={activePin} onHover={onPinHover} onShow={onPinShow} />
          </div>
        </div>
      ) : <pre className="overflow-x-auto rounded-md bg-surface-2 px-3.5 py-3 font-mono text-[12.5px] leading-[1.6] text-ink-2">{section.markdown}</pre>}
      <figcaption className="flex flex-wrap items-center gap-x-2 font-sans text-xs text-ink-3">
        <span>{`Figure ${figure}${section.caption ? ` · ${section.caption}` : ""}`}</span>
        {failed && <span className="text-ink-3">· couldn't draw this diagram</span>}
        {node && open && <button data-no-picture type="button" className={`${button} px-1.5 py-0 text-xs`} data-testid="diagram-open" onClick={onOpen}>Open</button>}
        {node && <DiagramActions figure={frame} name={fileName(section)} footer={{ ...source, figure }} numberable={section.kind === "mermaid"} drawn={drawn} />}
        {children}
      </figcaption>
    </figure>
  );
}
