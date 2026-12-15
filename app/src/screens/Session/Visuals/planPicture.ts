/* A picture of a plan as the reader shows it, for Export's PNG (ExportMenu). The page is painted
   onto a canvas by hand, from the layout the browser already did: each box's background and
   borders, its text a line at a time, its pictures, and each diagram as an SVG image of its own
   with its computed paint written in. Nothing is ever drawn through an SVG <foreignObject>:
   WebKit taints a canvas that draws one, and toBlob then throws. A diagram's foreignObject (an
   HTML label) is left out of its image for the same reason. */

/* The largest canvas WebKit and Chromium both encode; a longer plan is drawn a little smaller. */
const MAX_SIDE = 32767;
const MAX_AREA = 268_435_456;

type Rect = { x: number; y: number; w: number; h: number };
type Op =
  | { k: "fill"; r: Rect; color: string; radius: number; alpha: number }
  | { k: "stroke"; r: Rect; color: string; width: number; radius: number; alpha: number }
  | { k: "text"; text: string; r: Rect; font: string; color: string; spacing: string; align: CanvasTextAlign; lines: string; alpha: number }
  | { k: "image"; image: Promise<CanvasImageSource>; r: Rect; alpha: number }
  | { k: "clip"; r: Rect }
  | { k: "unclip" };

// Clear only when the colour has an alpha and it is 0: rgb(255, 0, 0) ends in 0 but is solid red.
const clear = (color: string) => {
  if (!color || color === "transparent") return true;
  const args = /\(([^)]*)\)$/.exec(color)?.[1];
  if (!args) return false;
  const alpha = args.includes("/") ? args.split("/")[1] : args.split(",")[3];
  return alpha !== undefined && parseFloat(alpha) === 0;
};
const px = (value: string) => parseFloat(value) || 0;
const scrolls = (overflow: string) => overflow !== "" && overflow !== "visible";
const scrollable = (overflow: string) => overflow === "auto" || overflow === "scroll";
// SVG presentation the page's stylesheet gives a diagram; an image of it sees none of that CSS.
const PAINT = ["color", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray", "stroke-dashoffset",
  "stroke-linecap", "stroke-linejoin", "opacity", "font-family", "font-size", "font-weight", "font-style", "text-anchor", "dominant-baseline", "visibility", "display"];
const SKIP = new Set(["script", "style", "template", "noscript", "head", "canvas", "video", "iframe", "object", "embed"]);

/* What an exported image names as its source: "plan title · Figure N · revision R" in a footer under
   the picture. A plan's own PNG has no figure. */
export interface ExportFooter {
  title: string;
  rev: number;
  figure?: number;
}

/* What a diagram export adds to the drawing: its source footer, and (`number`) 1..n over its mermaid
   nodes. Comment pins are never part of either: they are not in the svg. */
export interface DiagramExport {
  footer?: ExportFooter;
  number?: boolean;
}

const SVG_NS = "http://www.w3.org/2000/svg";
// The footer's height in CSS px, below the picture.
const FOOTER = 22;
const FOOTER_FONT = 11;
const FOOTER_INSET = 8;
const clip = (text: string) => (text.length > 90 ? `${text.slice(0, 89)}…` : text);
const footerLine = (f: ExportFooter) => [clip(f.title), f.figure ? `Figure ${f.figure}` : "", `revision ${f.rev}`].filter(Boolean).join(" · ");

function footerWidth(f: ExportFooter, ctx: CanvasRenderingContext2D | null): number {
  const line = footerLine(f);
  if (ctx) ctx.font = `${FOOTER_FONT}px sans-serif`;
  const metrics = ctx?.measureText(line);
  return Math.ceil(Math.max(metrics?.width ?? line.length * FOOTER_FONT, metrics?.actualBoundingBoxRight ?? 0) + 2 * FOOTER_INSET);
}

/* The footer, as a group in the units of the drawing it sits under: `unit` is one CSS px in them. */
function footerGroup(f: ExportFooter, x: number, y: number, unit: number, color: string): SVGGElement {
  const g = document.createElementNS(SVG_NS, "g");
  g.setAttribute("data-export-footer", "");
  g.setAttribute("data-revision", String(f.rev));
  if (f.figure) g.setAttribute("data-figure", String(f.figure));
  const text = document.createElementNS(SVG_NS, "text");
  text.setAttribute("x", String(x + FOOTER_INSET * unit));
  text.setAttribute("y", String(y + 15 * unit));
  text.setAttribute("fill", color);
  text.setAttribute("font-family", "sans-serif");
  text.setAttribute("font-size", String(FOOTER_FONT * unit));
  text.textContent = footerLine(f);
  g.appendChild(text);
  return g;
}

/* The plan's footer as an image of its own, `width` px wide, to be drawn under the picture. */
function footerImage(f: ExportFooter, width: number, color: string, background: string): Promise<CanvasImageSource> {
  const svg = document.createElementNS(SVG_NS, "svg");
  svg.setAttribute("xmlns", SVG_NS);
  svg.setAttribute("viewBox", `0 0 ${width} ${FOOTER}`);
  svg.setAttribute("width", String(width));
  svg.setAttribute("height", String(FOOTER));
  const back = document.createElementNS(SVG_NS, "rect");
  for (const [name, value] of Object.entries({ width, height: FOOTER, fill: background })) back.setAttribute(name, String(value));
  svg.append(back, footerGroup(f, 0, 0, 1, color));
  return load(new Image(), dataUrl(new XMLSerializer().serializeToString(svg)));
}

/* The plan inside `root` (its whole scrolled content, not just what is on screen), as a PNG at
   `scale` pixels per CSS pixel, with its source footer under it. */
export async function picturePlan(root: HTMLElement, scale = 2, footer?: ExportFooter): Promise<Blob> {
  const box = root.getBoundingClientRect();
  const pageWidth = Math.ceil(Math.max(box.width, root.scrollWidth));
  let width = pageWidth;
  const content = Math.ceil(Math.max(box.height, root.scrollHeight));
  if (!width || !content) throw new Error("The plan isn't on screen.");
  const height = content + (footer ? FOOTER : 0);
  const origin = { x: box.left - root.scrollLeft, y: box.top - root.scrollTop };
  const at = (r: DOMRect, offset: number): Rect => ({ x: r.left - origin.x + offset, y: r.top - origin.y, w: r.width, h: r.height });
  const margin = root.querySelector('[data-testid="plan-margin"]');
  const column = margin?.previousElementSibling;
  const columnEnd = column ? column.getBoundingClientRect().right - origin.x : 0;
  let marginOffset = 0;

  const ops: Op[] = [];
  walk(root, 1, true);
  const ground = backdrop(root);
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("This window can't draw a picture.");
  if (footer) {
    width = Math.max(width, footerWidth(footer, ctx));
    const r = { x: 0, y: content, w: width, h: FOOTER };
    ops.push({ k: "image", image: footerImage(footer, width, getComputedStyle(root).color || "#000000", ground), r, alpha: 1 });
  }
  const s = fit(width, height, scale);
  canvas.width = Math.max(1, Math.round(width * s));
  canvas.height = Math.max(1, Math.round(height * s));
  // A picture that won't load is left out; the rest of the plan is still drawn.
  const images = await Promise.all(ops.map((op) => (op.k === "image" ? op.image.catch(() => null) : null)));
  ctx.scale(s, s);
  ctx.fillStyle = ground;
  ctx.fillRect(0, 0, width, height);
  ops.forEach((op, i) => paint(ctx, op, images[i]));
  return encode(canvas);

  // `zoom` is the CSS zoom in effect (DocZoom.tsx): the rects include it, computed lengths don't.
  function walk(el: Element, alpha: number, top = false, zoom = 1, offset = 0) {
    if (SKIP.has(el.localName) || el.hasAttribute("data-no-picture")) return;
    const style = getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return;
    const opacity = style.opacity === "" ? 1 : px(style.opacity);
    if (opacity <= 0) return;
    alpha *= opacity;
    zoom *= px(style.zoom) || 1;
    if (el === margin) {
      // The text column is visited first. Keep its original gap to the notes after widening it.
      offset += marginOffset;
      width = Math.max(width, Math.ceil(pageWidth + marginOffset));
    }
    const rects = [...el.getClientRects()].map((r) => at(r, offset)).filter((r) => r.w > 0 && r.h > 0);
    const overflowX = style.overflowX || style.overflow;
    const overflowY = style.overflowY || style.overflow;
    const box = rects[0];
    if (!top && box && scrollable(overflowX) && el.scrollWidth > el.clientWidth) {
      // Expand the scrollport and undo its scroll for descendants. The DOM stays where the reader left it.
      box.w += (el.scrollWidth - el.clientWidth) * zoom;
      const right = box.x + box.w;
      width = Math.max(width, Math.ceil(right));
      if (column?.contains(el)) marginOffset = Math.max(marginOffset, right - columnEnd);
      offset += el.scrollLeft * zoom;
    }
    if (!top) rects.forEach((r) => decorate(r, style, alpha, zoom));
    if (el instanceof SVGSVGElement) {
      const r = rects[0];
      if (r) ops.push({ k: "image", image: svgImage(el, r), r, alpha });
      return;
    }
    if (el instanceof HTMLImageElement) {
      if (rects[0] && sameOrigin(el)) ops.push({ k: "image", image: loaded(el), r: rects[0], alpha });
      return;
    }
    if (style.display === "list-item" && style.listStyleType !== "none" && rects[0]) marker(el, rects[0], style, alpha, zoom);
    const clips = !top && box && (scrolls(overflowX) || scrolls(overflowY));
    if (clips) ops.push({ k: "clip", r: box });
    for (const node of el.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) text(node as Text, style, alpha, zoom, offset);
      else if (node.nodeType === Node.ELEMENT_NODE) walk(node as Element, alpha, false, zoom, offset);
    }
    if (clips) ops.push({ k: "unclip" });
  }

  function decorate(r: Rect, style: CSSStyleDeclaration, alpha: number, zoom: number) {
    const radius = px(style.borderTopLeftRadius) * zoom;
    if (!clear(style.backgroundColor)) ops.push({ k: "fill", r, color: style.backgroundColor, radius, alpha });
    const sides = (["Top", "Right", "Bottom", "Left"] as const).map((side) => ({
      side,
      width: style.getPropertyValue(`border-${side.toLowerCase()}-style`) === "none" ? 0 : px(style.getPropertyValue(`border-${side.toLowerCase()}-width`)) * zoom,
      color: style.getPropertyValue(`border-${side.toLowerCase()}-color`),
    })).filter((b) => b.width > 0 && !clear(b.color));
    if (radius > 0 && sides.length === 4 && sides.every((b) => b.width === sides[0].width && b.color === sides[0].color)) {
      ops.push({ k: "stroke", r, color: sides[0].color, width: sides[0].width, radius, alpha });
      return;
    }
    for (const b of sides) {
      const edge = b.side === "Top" ? { ...r, h: b.width } : b.side === "Bottom" ? { ...r, y: r.y + r.h - b.width, h: b.width }
        : b.side === "Left" ? { ...r, w: b.width } : { ...r, x: r.x + r.w - b.width, w: b.width };
      ops.push({ k: "fill", r: edge, color: b.color, radius: 0, alpha });
    }
  }

  // The words of a text node, gathered into one run per line as the browser laid them out.
  function text(node: Text, style: CSSStyleDeclaration, alpha: number, zoom: number, offset: number) {
    const data = node.data;
    const range = document.createRange();
    const spacing = px(style.letterSpacing) ? `${px(style.letterSpacing) * zoom}px` : "normal";
    let run: { start: number; end: number; r: Rect } | null = null;
    const flush = () => {
      if (!run) return;
      ops.push({ k: "text", text: transform(data.slice(run.start, run.end), style.textTransform), r: run.r, font: font(style, zoom), color: style.color,
        spacing, align: "left", lines: style.textDecorationLine ?? "", alpha });
      run = null;
    };
    for (const word of data.matchAll(/\S+/g)) {
      const start = word.index, end = start + word[0].length;
      range.setStart(node, start);
      range.setEnd(node, end);
      const r = [...(range.getClientRects?.() ?? [])].map((r) => at(r, offset)).find((x) => x.w > 0 && x.h > 0);
      if (!r) continue;
      if (run && Math.abs(run.r.y - r.y) < 1) {
        run.end = end;
        run.r = { ...run.r, w: r.x + r.w - run.r.x, h: Math.max(run.r.h, r.h) };
      } else {
        flush();
        run = { start, end, r };
      }
    }
    flush();
    range.detach?.();
  }

  // A list item's bullet or number, just left of its first line.
  function marker(el: Element, r: Rect, style: CSSStyleDeclaration, alpha: number, zoom: number) {
    const list = el.parentElement;
    const items = list ? [...list.children].filter((c) => getComputedStyle(c).display === "list-item") : [el];
    const start = list instanceof HTMLOListElement ? list.start : 1;
    const type = style.listStyleType;
    const label = type === "disc" ? "•" : type === "circle" ? "◦" : type === "square" ? "▪" : `${start + items.indexOf(el)}.`;
    const size = (px(style.fontSize) || 16) * zoom;
    const line = px(style.lineHeight) * zoom || size * 1.2;
    ops.push({ k: "text", text: label, r: { x: r.x - size * 0.5, y: r.y + (line - size * 1.2) / 2 + px(style.paddingTop) * zoom, w: size * 2, h: size * 1.2 },
      font: font(style, zoom), color: style.color, spacing: "normal", align: "right", lines: "", alpha });
  }
}

const fit = (width: number, height: number, scale: number) => Math.min(scale, MAX_SIDE / width, MAX_SIDE / height, Math.sqrt(MAX_AREA / (width * height)));

function encode(canvas: HTMLCanvasElement) {
  return new Promise<Blob>((resolve, reject) => {
    try {
      canvas.toBlob((blob) => (blob ? resolve(blob) : reject(new Error("The picture came out empty."))), "image/png");
    } catch (e) {
      reject(e);
    }
  });
}

const font = (style: CSSStyleDeclaration, zoom: number) =>
  [style.fontStyle, style.fontWeight, `${(px(style.fontSize) || 16) * zoom}px`, style.fontFamily || "sans-serif"].filter(Boolean).join(" ");

function transform(text: string, how: string) {
  if (how === "uppercase") return text.toUpperCase();
  if (how === "lowercase") return text.toLowerCase();
  return text;
}

/* What the plan is drawn on: the first background behind it. */
function backdrop(el: Element | null): string {
  for (; el; el = el.parentElement) {
    const color = getComputedStyle(el).backgroundColor;
    if (!clear(color)) return color;
  }
  return "#ffffff";
}

function paint(ctx: CanvasRenderingContext2D, op: Op, image: CanvasImageSource | null) {
  if (op.k === "clip") {
    ctx.save();
    ctx.beginPath();
    ctx.rect(op.r.x, op.r.y, op.r.w, op.r.h);
    ctx.clip();
    return;
  }
  if (op.k === "unclip") {
    ctx.restore();
    return;
  }
  ctx.globalAlpha = op.alpha;
  if (op.k === "fill") {
    ctx.fillStyle = op.color;
    if (op.radius > 0 && ctx.roundRect) {
      ctx.beginPath();
      ctx.roundRect(op.r.x, op.r.y, op.r.w, op.r.h, op.radius);
      ctx.fill();
    } else ctx.fillRect(op.r.x, op.r.y, op.r.w, op.r.h);
  } else if (op.k === "stroke") {
    const half = op.width / 2;
    ctx.strokeStyle = op.color;
    ctx.lineWidth = op.width;
    ctx.beginPath();
    if (ctx.roundRect) ctx.roundRect(op.r.x + half, op.r.y + half, op.r.w - op.width, op.r.h - op.width, Math.max(0, op.radius - half));
    else ctx.rect(op.r.x + half, op.r.y + half, op.r.w - op.width, op.r.h - op.width);
    ctx.stroke();
  } else if (op.k === "text") {
    ctx.font = op.font;
    ctx.fillStyle = op.color;
    ctx.textAlign = op.align;
    ctx.textBaseline = "alphabetic";
    if ("letterSpacing" in ctx) ctx.letterSpacing = op.spacing && op.spacing !== "normal" ? op.spacing : "0px";
    const m = ctx.measureText(op.text);
    // A range's box is the font's ascent over its descent, so the baseline sits the descent above its foot.
    const descent = m.fontBoundingBoxDescent ?? op.r.h * 0.22;
    const baseline = op.r.y + op.r.h - (Number.isFinite(descent) ? descent : op.r.h * 0.22);
    const x = op.r.x;
    ctx.fillText(op.text, x, baseline, op.align === "left" ? Math.max(op.r.w, 1) : undefined);
    const size = parseFloat(op.font.match(/([\d.]+)px/)?.[1] ?? "16");
    const thick = Math.max(1, size / 16);
    const w = op.align === "left" ? op.r.w : m.width;
    if (op.lines.includes("underline")) ctx.fillRect(x, baseline + thick * 1.5, w, thick);
    if (op.lines.includes("line-through")) ctx.fillRect(x, baseline - size * 0.3, w, thick);
  } else if (op.k === "image" && image) {
    ctx.drawImage(image, op.r.x, op.r.y, op.r.w, op.r.h);
  }
  ctx.globalAlpha = 1;
}

/* A diagram as an image of its own: its paint written into each element (the page's CSS doesn't
   reach an image), sized as shown, with no foreign content. */
function svgImage(svg: SVGSVGElement, r: Rect): Promise<CanvasImageSource> {
  return load(new Image(), dataUrl(standaloneSvg(svg, r.w, r.h)));
}

const dataUrl = (source: string) => `data:image/svg+xml;charset=utf-8,${encodeURIComponent(source)}`;

/* A theme colour as the page resolves it now: `currentColor` and `var(--x)` mean nothing outside the page. */
function resolved(value: string, el: Element, style: CSSStyleDeclaration) {
  return value
    .replace(/currentcolor/gi, style.color || "#000000")
    .replace(/var\(\s*(--[\w-]+)\s*(?:,\s*([^)]*))?\)/g, (_, name: string, fallback?: string) =>
      getComputedStyle(el).getPropertyValue(name).trim() || getComputedStyle(document.documentElement).getPropertyValue(name).trim() || fallback?.trim() || "");
}

/* A diagram as a file that stands alone: its paint written into each element as resolved colours (the
   page's CSS and theme variables don't reach a file), a viewBox, a size, and no foreign content. */
export function standaloneSvg(svg: SVGSVGElement, width: number, height: number, background?: string, extra: DiagramExport = {}, exportWidth?: number): string {
  const copy = svg.cloneNode(true) as SVGSVGElement;
  const from = [svg, ...svg.querySelectorAll("*")];
  const to = [copy, ...copy.querySelectorAll("*")];
  from.forEach((el, i) => {
    const style = getComputedStyle(el);
    const paint = PAINT.map((p) => [p, resolved(style.getPropertyValue(p), el, style)] as const).filter(([, v]) => v).map(([p, v]) => `${p}:${v}`).join(";");
    if (paint) to[i].setAttribute("style", paint);
    else to[i].removeAttribute("style");
    // A colour given as an attribute (fill="currentColor") is resolved the same way.
    for (const attr of ["fill", "stroke", "stop-color", "color"]) {
      const value = to[i].getAttribute(attr);
      if (value) to[i].setAttribute(attr, resolved(value, el, style));
    }
  });
  if (extra.number) numberBoxes(svg, copy);
  copy.querySelectorAll("foreignObject, script, image").forEach((el) => el.remove());
  copy.querySelectorAll("a").forEach((link) => {
    const group = document.createElementNS(SVG_NS, "g");
    for (const attr of link.attributes) {
      if (attr.name !== "href" && attr.name !== "xlink:href") group.setAttributeNS(attr.namespaceURI, attr.name, attr.value);
    }
    group.append(...link.childNodes);
    link.replaceWith(group);
  });
  copy.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  if (!copy.getAttribute("viewBox")) {
    const [w, h] = [svg.getAttribute("width"), svg.getAttribute("height")].map((v) => parseFloat(v ?? ""));
    if (w > 0 && h > 0) copy.setAttribute("viewBox", `0 0 ${w} ${h}`);
  }
  copy.setAttribute("height", String(height));
  if (extra.footer) {
    // Use the drawing's original scale to extend the viewBox around the footer.
    exportWidth ??= Math.max(width, footerWidth(extra.footer, document.createElement("canvas").getContext("2d")));
    const [x, y, w, h] = (copy.getAttribute("viewBox") ?? `0 0 ${width} ${height - FOOTER}`).trim().split(/[\s,]+/).map(Number);
    const unit = w / width;
    copy.setAttribute("viewBox", `${x} ${y} ${exportWidth * unit} ${h + FOOTER * unit}`);
    copy.appendChild(footerGroup(extra.footer, x, y + h, unit, getComputedStyle(svg).color || "#000000"));
  }
  copy.setAttribute("width", String(exportWidth ?? width));
  if (background) {
    const [x, y, w, h] = (copy.getAttribute("viewBox") ?? `0 0 ${width} ${height}`).trim().split(/[\s,]+/).map(Number);
    const rect = document.createElementNS(SVG_NS, "rect");
    for (const [name, value] of Object.entries({ x, y, width: w, height: h, fill: background })) rect.setAttribute(name, String(value));
    copy.insertBefore(rect, copy.firstChild);
  }
  return new XMLSerializer().serializeToString(copy);
}

/* 1..n over a mermaid drawing's nodes, in the order they are drawn, each at its box's top left, so
   "Fig 2, box 3" names one box. Added to the copy only; the page's drawing is untouched. */
function numberBoxes(svg: SVGSVGElement, copy: SVGSVGElement) {
  const from = [...svg.querySelectorAll<SVGGraphicsElement>("g.node")];
  const to = [...copy.querySelectorAll("g.node")];
  from.forEach((node, i) => {
    // The node's box in its own units (its group's transform places it); a drawing that isn't laid out gets a corner.
    const box = typeof node.getBBox === "function" ? node.getBBox() : null;
    const [x, y] = box && (box.width || box.height) ? [box.x, box.y] : [-12, -12];
    const badge = document.createElementNS(SVG_NS, "g");
    badge.setAttribute("data-export-box", String(i + 1));
    const id = node.getAttribute("data-id");
    if (id) badge.setAttribute("data-node", id);
    const disc = document.createElementNS(SVG_NS, "circle");
    for (const [name, value] of Object.entries({ cx: x, cy: y, r: 9, fill: "#2563eb", stroke: "#ffffff", "stroke-width": 1.5 })) disc.setAttribute(name, String(value));
    const label = document.createElementNS(SVG_NS, "text");
    for (const [name, value] of Object.entries({ x, y: y + 3.5, fill: "#ffffff", "text-anchor": "middle", "font-family": "sans-serif", "font-size": 10, "font-weight": 700 })) label.setAttribute(name, String(value));
    label.textContent = String(i + 1);
    badge.append(disc, label);
    to[i]?.appendChild(badge);
  });
}

/* A diagram at its natural size (its viewBox, else its own width and height, else as shown), on the page's backdrop. */
function diagramSize(svg: SVGSVGElement, shown = svg.getBoundingClientRect()) {
  const box = (svg.getAttribute("viewBox") ?? "").trim().split(/[\s,]+/).map(Number);
  const attrs = [svg.getAttribute("width"), svg.getAttribute("height")].map((v) => parseFloat(v ?? ""));
  const [width, height] = box.length === 4 && box[2] > 0 && box[3] > 0 ? [box[2], box[3]] : attrs[0] > 0 && attrs[1] > 0 ? attrs : [shown.width, shown.height];
  if (!(width > 0 && height > 0)) throw new Error("The diagram isn't on screen.");
  return { width, height };
}

/* A diagram as a file: with its source footer under it, and its boxes numbered if asked. The footer's
   band is added to the drawing's height. */
export function diagramSvg(svg: SVGSVGElement, extra: DiagramExport = {}): string {
  const { width, height } = diagramSize(svg);
  return standaloneSvg(svg, width, height + (extra.footer ? FOOTER : 0), backdrop(svg), extra);
}

/* A diagram as a PNG at `scale` pixels per CSS pixel; the drawing is the same standalone svg as the file. */
export async function pictureDiagram(svg: SVGSVGElement, scale = 2, extra: DiagramExport = {}): Promise<Blob> {
  const shown = svg.getBoundingClientRect();
  const size = diagramSize(svg, shown);
  // Small viewBox units can fill the reader's column. Keep that width in the raster,
  // and keep the natural resolution of drawings that the reader scales down.
  const drawingWidth = Math.max(size.width, shown.width);
  const height = size.height * (drawingWidth / size.width) + (extra.footer ? FOOTER : 0);
  const canvas = document.createElement("canvas");
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("This window can't draw a picture.");
  const width = extra.footer ? Math.max(drawingWidth, footerWidth(extra.footer, ctx)) : drawingWidth;
  const s = fit(width, height, scale);
  const image = await load(new Image(), dataUrl(standaloneSvg(svg, drawingWidth, height, undefined, extra, width)));
  canvas.width = Math.max(1, Math.round(width * s));
  canvas.height = Math.max(1, Math.round(height * s));
  ctx.scale(s, s);
  ctx.fillStyle = backdrop(svg);
  ctx.fillRect(0, 0, width, height);
  ctx.drawImage(image, 0, 0, width, height);
  return encode(canvas);
}

/* A picture from somewhere else would taint the canvas: only the page's own, data: and blob: ones are drawn. */
function sameOrigin(img: HTMLImageElement) {
  try {
    const url = new URL(img.currentSrc || img.src, location.href);
    return url.protocol === "data:" || url.protocol === "blob:" || url.origin === location.origin;
  } catch {
    return false;
  }
}

const loaded = (img: HTMLImageElement) => (img.complete && img.naturalWidth ? Promise.resolve(img) : load(new Image(), img.currentSrc || img.src));

function load(img: HTMLImageElement, src: string) {
  return new Promise<HTMLImageElement>((resolve, reject) => {
    img.onload = () => resolve(img);
    img.onerror = () => reject(new Error("A diagram or picture in the plan couldn't be drawn."));
    img.src = src;
  });
}
