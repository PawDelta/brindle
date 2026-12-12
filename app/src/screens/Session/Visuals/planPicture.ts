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

const clear = (color: string) => !color || color === "transparent" || /,\s*0\s*\)$|\/\s*0\s*\)$/.test(color);
const px = (value: string) => parseFloat(value) || 0;
const scrolls = (overflow: string) => overflow !== "" && overflow !== "visible";
// SVG presentation the page's stylesheet gives a diagram; an image of it sees none of that CSS.
const PAINT = ["color", "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-dasharray", "stroke-dashoffset",
  "stroke-linecap", "stroke-linejoin", "opacity", "font-family", "font-size", "font-weight", "font-style", "text-anchor", "dominant-baseline", "visibility", "display"];
const SKIP = new Set(["script", "style", "template", "noscript", "head", "canvas", "video", "iframe", "object", "embed"]);

/* The plan inside `root` (its whole scrolled content, not just what is on screen), as a PNG at
   `scale` pixels per CSS pixel. */
export async function picturePlan(root: HTMLElement, scale = 2): Promise<Blob> {
  const box = root.getBoundingClientRect();
  const width = Math.ceil(Math.max(box.width, root.scrollWidth));
  const height = Math.ceil(Math.max(box.height, root.scrollHeight));
  if (!width || !height) throw new Error("The plan isn't on screen.");
  const s = fit(width, height, scale);
  const origin = { x: box.left - root.scrollLeft, y: box.top - root.scrollTop };
  const at = (r: { left: number; top: number; width: number; height: number }): Rect => ({ x: r.left - origin.x, y: r.top - origin.y, w: r.width, h: r.height });

  const ops: Op[] = [];
  walk(root, 1, true);
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width * s));
  canvas.height = Math.max(1, Math.round(height * s));
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("This window can't draw a picture.");
  const images = await Promise.all(ops.map((op) => (op.k === "image" ? op.image : null)));
  ctx.scale(s, s);
  ctx.fillStyle = backdrop(root);
  ctx.fillRect(0, 0, width, height);
  ops.forEach((op, i) => paint(ctx, op, images[i]));
  return encode(canvas);

  function walk(el: Element, alpha: number, top = false) {
    if (SKIP.has(el.localName) || el.hasAttribute("data-no-picture")) return;
    const style = getComputedStyle(el);
    if (style.display === "none" || style.visibility === "hidden") return;
    const opacity = style.opacity === "" ? 1 : px(style.opacity);
    if (opacity <= 0) return;
    alpha *= opacity;
    const rects = [...el.getClientRects()].map(at).filter((r) => r.w > 0 && r.h > 0);
    if (!top) rects.forEach((r) => decorate(r, style, alpha));
    if (el instanceof SVGSVGElement) {
      const r = rects[0];
      if (r) ops.push({ k: "image", image: svgImage(el, r), r, alpha });
      return;
    }
    if (el instanceof HTMLImageElement) {
      if (rects[0] && sameOrigin(el)) ops.push({ k: "image", image: loaded(el), r: rects[0], alpha });
      return;
    }
    if (style.display === "list-item" && style.listStyleType !== "none" && rects[0]) marker(el, rects[0], style, alpha);
    const clips = !top && rects[0] && (scrolls(style.overflowX) || scrolls(style.overflowY));
    if (clips) ops.push({ k: "clip", r: rects[0] });
    for (const node of el.childNodes) {
      if (node.nodeType === Node.TEXT_NODE) text(node as Text, style, alpha);
      else if (node.nodeType === Node.ELEMENT_NODE) walk(node as Element, alpha);
    }
    if (clips) ops.push({ k: "unclip" });
  }

  function decorate(r: Rect, style: CSSStyleDeclaration, alpha: number) {
    const radius = px(style.borderTopLeftRadius);
    if (!clear(style.backgroundColor)) ops.push({ k: "fill", r, color: style.backgroundColor, radius, alpha });
    const sides = (["Top", "Right", "Bottom", "Left"] as const).map((side) => ({
      side,
      width: style.getPropertyValue(`border-${side.toLowerCase()}-style`) === "none" ? 0 : px(style.getPropertyValue(`border-${side.toLowerCase()}-width`)),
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
  function text(node: Text, style: CSSStyleDeclaration, alpha: number) {
    const data = node.data;
    const range = document.createRange();
    let run: { start: number; end: number; r: Rect } | null = null;
    const flush = () => {
      if (!run) return;
      ops.push({ k: "text", text: transform(data.slice(run.start, run.end), style.textTransform), r: run.r, font: font(style), color: style.color,
        spacing: style.letterSpacing, align: "left", lines: style.textDecorationLine ?? "", alpha });
      run = null;
    };
    for (const word of data.matchAll(/\S+/g)) {
      const start = word.index, end = start + word[0].length;
      range.setStart(node, start);
      range.setEnd(node, end);
      const r = [...(range.getClientRects?.() ?? [])].map(at).find((x) => x.w > 0 && x.h > 0);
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
  function marker(el: Element, r: Rect, style: CSSStyleDeclaration, alpha: number) {
    const list = el.parentElement;
    const items = list ? [...list.children].filter((c) => getComputedStyle(c).display === "list-item") : [el];
    const start = list instanceof HTMLOListElement ? list.start : 1;
    const type = style.listStyleType;
    const label = type === "disc" ? "•" : type === "circle" ? "◦" : type === "square" ? "▪" : `${start + items.indexOf(el)}.`;
    const size = px(style.fontSize) || 16;
    const line = px(style.lineHeight) || size * 1.2;
    ops.push({ k: "text", text: label, r: { x: r.x - size * 0.5, y: r.y + (line - size * 1.2) / 2 + px(style.paddingTop), w: size * 2, h: size * 1.2 },
      font: font(style), color: style.color, spacing: "normal", align: "right", lines: "", alpha });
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

const font = (style: CSSStyleDeclaration) => [style.fontStyle, style.fontWeight, style.fontSize || "16px", style.fontFamily || "sans-serif"].filter(Boolean).join(" ");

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
export function standaloneSvg(svg: SVGSVGElement, width: number, height: number, background?: string): string {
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
  copy.querySelectorAll("foreignObject, script, image, a").forEach((el) => el.remove());
  copy.setAttribute("xmlns", "http://www.w3.org/2000/svg");
  if (!copy.getAttribute("viewBox")) {
    const [w, h] = [svg.getAttribute("width"), svg.getAttribute("height")].map((v) => parseFloat(v ?? ""));
    if (w > 0 && h > 0) copy.setAttribute("viewBox", `0 0 ${w} ${h}`);
  }
  copy.setAttribute("width", String(width));
  copy.setAttribute("height", String(height));
  if (background) {
    const [x, y, w, h] = (copy.getAttribute("viewBox") ?? `0 0 ${width} ${height}`).trim().split(/[\s,]+/).map(Number);
    const rect = document.createElementNS("http://www.w3.org/2000/svg", "rect");
    for (const [name, value] of Object.entries({ x, y, width: w, height: h, fill: background })) rect.setAttribute(name, String(value));
    copy.insertBefore(rect, copy.firstChild);
  }
  return new XMLSerializer().serializeToString(copy);
}

/* A diagram at its natural size (its viewBox, else its own width and height, else as shown), on the page's backdrop. */
function diagramSize(svg: SVGSVGElement) {
  const box = (svg.getAttribute("viewBox") ?? "").trim().split(/[\s,]+/).map(Number);
  const attrs = [svg.getAttribute("width"), svg.getAttribute("height")].map((v) => parseFloat(v ?? ""));
  const shown = svg.getBoundingClientRect();
  const [width, height] = box.length === 4 && box[2] > 0 && box[3] > 0 ? [box[2], box[3]] : attrs[0] > 0 && attrs[1] > 0 ? attrs : [shown.width, shown.height];
  if (!(width > 0 && height > 0)) throw new Error("The diagram isn't on screen.");
  return { width, height };
}

export function diagramSvg(svg: SVGSVGElement): string {
  const { width, height } = diagramSize(svg);
  return standaloneSvg(svg, width, height, backdrop(svg));
}

/* A diagram as a PNG at `scale` pixels per CSS pixel. */
export async function pictureDiagram(svg: SVGSVGElement, scale = 2): Promise<Blob> {
  const { width, height } = diagramSize(svg);
  const s = fit(width, height, scale);
  const image = await load(new Image(), dataUrl(standaloneSvg(svg, width, height)));
  const canvas = document.createElement("canvas");
  canvas.width = Math.max(1, Math.round(width * s));
  canvas.height = Math.max(1, Math.round(height * s));
  const ctx = canvas.getContext("2d");
  if (!ctx) throw new Error("This window can't draw a picture.");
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
