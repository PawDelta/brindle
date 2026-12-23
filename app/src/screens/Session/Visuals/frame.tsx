/* Where a visual's page renders: one interface, and the component behind it.

   The page runs in a separate child webview on the brindle-visual:// scheme (owner amendment 8:
   design/visualizer-build-plan-amendments.md), so a hung page can't freeze the app's own webview.
   The shell's side is app/src-tauri/src/visual_scheme.rs. Browser development uses a placeholder.

   The host, not the page, says which visual a message came from (the child webview's label), and
   the reader drops one from any other: a page can't speak for another visual or an older revision. */

import { useCallback, useState, type ComponentType } from "react";
import { isTauri } from "@tauri-apps/api/core";
import { NativeFrame } from "./NativeFrame";

/* What the frame shows: a session's visual at a revision, or a kept copy (Knowledge › Kept visuals). */
export type VisualSource = { kind: "session"; id: string; rev: number } | { kind: "kept"; id: string };

/* The scheme's URL for a source (WebView2 maps it to http://brindle-visual.localhost/…). */
export function visualSrc(source: VisualSource): string {
  return source.kind === "kept" ? `brindle-visual://kept/${source.id}` : `brindle-visual://${source.id}/r${source.rev}`;
}

export const sameSource = (a: VisualSource, b: VisualSource): boolean =>
  a.kind === b.kind && a.id === b.id && (a.kind === "kept" || (b.kind === "session" && a.rev === b.rev));

/* What a page may post to the host (the wave-1 contract's frame → host). A snapshot is worker 5's (export). */
/* A snapshot, or word that it can't come (too big to post, or the post failed), answers the host's
   ask numbered `attempt` (the frame's snapshotRequest). */
export type FrameMessage = { type: "choice"; option: string } | { type: "brindle.esc" } | { type: "brindle.snapshot"; attempt: number; html: string }
  | { type: "brindle.snapshot.failed"; attempt: number } | ({ type: "brindle.zoom" } & ZoomAsk);

export function frameMessage(data: unknown): FrameMessage | null {
  if (!data || typeof data !== "object") return null;
  const m = data as { type?: unknown; option?: unknown; html?: unknown; attempt?: unknown; dir?: unknown; factor?: unknown; x?: unknown; y?: unknown };
  const attempt = typeof m.attempt === "number" && Number.isInteger(m.attempt) ? m.attempt : null;
  if (m.type === "brindle.zoom" && (m.dir === "in" || m.dir === "out" || m.dir === "reset")) {
    const num = (v: unknown) => typeof v === "number" && Number.isFinite(v) ? v : undefined;
    return { type: "brindle.zoom", dir: m.dir, factor: num(m.factor), x: num(m.x), y: num(m.y) };
  }
  if (m.type === "brindle.snapshot" && attempt !== null && typeof m.html === "string") return { type: "brindle.snapshot", attempt, html: m.html };
  if (m.type === "brindle.snapshot.failed" && attempt !== null) return { type: "brindle.snapshot.failed", attempt };
  if (m.type === "brindle.esc") return { type: "brindle.esc" };
  if (m.type === "choice" && typeof m.option === "string") return { type: "choice", option: m.option };
  return null;
}

/* Export fidelity. A snapshot is the page's outerHTML, and the daemon's sanitiser (visual_export.py)
   keeps only literal presentation values, with limited support for @media. So before it
   goes, the host renders the snapshot inert (no script, nothing fetched) in a hidden frame, reads
   each element's computed presentation values in the requested app theme, and writes them
   as literal classes. The page's own declarations of those
   properties are removed, so what's left (layout) can't contradict them. */

const SVG = "http://www.w3.org/2000/svg";
const SIDES = ["top", "right", "bottom", "left"];
const CORNERS = ["top-left", "top-right", "bottom-right", "bottom-left"];
/* Inherited text values: written for every element, so no user-agent default can differ. */
const TEXT = ["color", "font-family", "font-size", "font-weight", "font-style", "font-variant-numeric", "line-height",
  "letter-spacing", "text-transform", "text-align", "white-space"];
/* Box values, written only when they aren't the initial value. */
const BOX = ["background-color", "background-image", ...SIDES.flatMap((side) => ["style", "width", "color"].map((part) => `border-${side}-${part}`)),
  ...CORNERS.map((corner) => `border-${corner}-radius`), "box-shadow", "opacity", "text-decoration-line"];
/* SVG references (a gradient, an arrowhead) go back as attributes, and only to the page's own #id. */
const REFERENCES = ["fill", "stroke", "marker-start", "marker-mid", "marker-end"];
const PAINT = ["fill", "fill-opacity", "stroke", "stroke-width", "stroke-dasharray", "stroke-linecap", "stroke-linejoin",
  "stroke-opacity", "text-anchor", "marker-start", "marker-mid", "marker-end"];
const STOP = ["stop-color", "stop-opacity"];
/* Layout values the browser answers as declared (variables resolved), whatever the window's size. */
const LAYOUT = ["display", "position", "box-sizing", "overflow-x", "overflow-y", "flex-direction", "flex-wrap", "flex-grow",
  "flex-shrink", "flex-basis", "order", "align-items", "align-content", "align-self", "justify-content", "justify-items",
  "justify-self", "row-gap", "column-gap", "grid-auto-flow", "grid-column-start", "grid-column-end", "grid-row-start",
  "grid-row-end", "min-width", "max-width", "min-height", "max-height", "z-index", "vertical-align", "table-layout",
  "border-collapse", "border-spacing", "list-style-type", "text-overflow", "word-break", "overflow-wrap", "visibility", "aspect-ratio"];
/* Layout values the browser answers in pixels for this window. The page's own declarations of them
   stay (a percentage or an auto margin keeps working at any width), and a literal is written only
   where the export wouldn't otherwise reproduce them: see inlineStyles. Rows keep their authored
   rules so text can wrap without pinning the resulting row heights. */
const SIZED = [...SIDES.flatMap((side) => [`margin-${side}`, `padding-${side}`]), ...SIDES, "grid-template-columns"];
/* Presentation properties allowed by visual_export.py. */
const KEPT = new Set([...TEXT, ...BOX, ...LAYOUT, ...SIZED, ...STOP, ...PAINT.filter((name) => !name.startsWith("marker-")),
  "background", "background-size", "background-position", "background-repeat", "font", "text-decoration",
  "text-decoration-color", "text-decoration-style", "margin", "padding", "border", "border-color", "border-style",
  "border-width", "border-radius", ...SIDES.map((side) => `border-${side}`), "width", "height", "overflow", "gap",
  "grid", "grid-template", "grid-template-rows", "grid-template-areas", "grid-auto-columns", "grid-auto-rows",
  "grid-column", "grid-row", "grid-area", "place-items", "place-content", "place-self", "flex", "flex-flow", "inset",
  "list-style", "list-style-position", "caption-side", "dominant-baseline"]);
const SHORTHANDS: Record<string, string[]> = {
  margin: SIDES.map((side) => `margin-${side}`), padding: SIDES.map((side) => `padding-${side}`), inset: SIDES,
  background: ["background-color", "background-image", "background-size", "background-position", "background-repeat"],
  font: [...TEXT.filter((name) => name.startsWith("font-")), "line-height"],
  border: SIDES.flatMap((side) => ["style", "width", "color"].map((part) => `border-${side}-${part}`)),
  "border-radius": CORNERS.map((corner) => `border-${corner}-radius`),
  ...Object.fromEntries(["style", "width", "color"].map((part) => [`border-${part}`, SIDES.map((side) => `border-${side}-${part}`)])),
  ...Object.fromEntries(SIDES.map((side) => [`border-${side}`, ["style", "width", "color"].map((part) => `border-${side}-${part}`)])),
  "text-decoration": ["text-decoration-line"], overflow: ["overflow-x", "overflow-y"], gap: ["row-gap", "column-gap"],
  grid: ["grid-template-columns", "grid-template-rows", "grid-template-areas", "grid-auto-flow", "grid-auto-columns", "grid-auto-rows"],
  "grid-template": ["grid-template-columns", "grid-template-rows", "grid-template-areas"],
  "grid-column": ["grid-column-start", "grid-column-end"], "grid-row": ["grid-row-start", "grid-row-end"],
  "grid-area": ["grid-column-start", "grid-column-end", "grid-row-start", "grid-row-end"],
  "place-items": ["align-items", "justify-items"], "place-content": ["align-content", "justify-content"],
  "place-self": ["align-self", "justify-self"], flex: ["flex-grow", "flex-shrink", "flex-basis"],
  "flex-flow": ["flex-direction", "flex-wrap"], "list-style": ["list-style-type", "list-style-position"],
};
const KEPT_FUNCTIONS = new Set(["repeat", "minmax", "rgb", "rgba", "hsl", "hsla", "hwb", "lab", "lch", "oklab", "oklch", "color",
  "color-mix", "calc", "min", "max", "clamp", "fit-content", "linear-gradient", "radial-gradient", "conic-gradient",
  "repeating-linear-gradient", "repeating-radial-gradient"]);
const FLAT = /^[A-Za-z0-9_#., >+~*-]+$/;
const PSEUDO_ELEMENT = /::?(?:before|after)(?=$|[\s,>+~])/g;
const INITIAL: Record<string, string[]> = {
  "background-color": ["rgba(0, 0, 0, 0)", "transparent"], "background-image": ["none"], "box-shadow": ["none"],
  opacity: ["1"], "text-decoration-line": ["none"], ...Object.fromEntries(CORNERS.map((corner) => [`border-${corner}-radius`, ["0px"]])),
  content: ["none"], "marker-start": ["none"], "marker-mid": ["none"], "marker-end": ["none"],
  position: ["static"], "box-sizing": ["content-box"], "flex-direction": ["row"], "flex-wrap": ["nowrap"], "flex-grow": ["0"],
  "flex-shrink": ["1"], "flex-basis": ["auto"], order: ["0"], "align-items": ["normal"], "align-content": ["normal"],
  "align-self": ["auto"], "justify-content": ["normal"], "justify-items": ["normal", "legacy"], "justify-self": ["auto"],
  "row-gap": ["normal"], "column-gap": ["normal"], "grid-auto-flow": ["row"], "grid-column-start": ["auto"],
  "grid-column-end": ["auto"], "grid-row-start": ["auto"], "grid-row-end": ["auto"], "min-width": ["auto", "0px"],
  "max-width": ["none"], "min-height": ["auto", "0px"], "max-height": ["none"], "z-index": ["auto"], "table-layout": ["auto"],
  "text-overflow": ["clip"], "word-break": ["normal"], "overflow-wrap": ["normal"], visibility: ["visible"],
  "aspect-ratio": ["auto"],
};
/* The user agent styles these itself, so their box values are always written. */
const UA_BOXED = new Set(["a", "u", "s", "ins", "del", "hr", "mark", "abbr"]);
/* The page's own declarations that the captured values replace (shorthands included). Sized values
   aren't: where they depend on the window, the page's declaration is what's kept. */
const REPLACED = new Set([...TEXT, ...BOX, ...PAINT, ...STOP, ...LAYOUT, "content", "background", "border", "border-color", "border-style",
  "border-width", "border-radius", ...SIDES.map((side) => `border-${side}`), "font", "text-decoration", "text-decoration-color",
  "text-decoration-style", "marker", "overflow", "flex", "flex-flow", "gap", "place-items", "place-content", "place-self",
  "grid-column", "grid-row", "grid-area", "color-scheme"]);
const NOT_STYLED = new Set(["head", "style", "script", "template", "noscript"]);
const FETCHES = /url\s*\(|image-set|image\(|\\|</i;
const QUOTED = /^"[^"\\]*"$/;

export type ColorScheme = "light" | "dark";
/* What getComputedStyle answers, for one element (or one of its pseudo-elements). */
export type StyleReader = (element: Element, pseudo?: string) => { getPropertyValue(name: string): string };
type Captured = Record<string, string>;

const SCHEME_QUERY = /\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)/gi;
const SINGLE_SCHEME_QUERY = /^\s*(?:(?:only\s+)?(all|screen)\s+and\s+)?\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)\s*$/i;

/* Rewrite prefers-color-scheme conditions in a media query list so they answer `scheme`,
   regardless of the OS scheme or viewport width (including width 0). */
export function rewriteSchemeMedia(text: string, scheme: ColorScheme): string {
  return text.split(",").map((part) => {
    if (!/prefers-color-scheme/i.test(part)) return part;
    const simple = SINGLE_SCHEME_QUERY.exec(part);
    if (simple) return simple[2].toLowerCase() === scheme ? (simple[1]?.toLowerCase() || "all") : "not all";
    const replaced = part.replace(SCHEME_QUERY, (_, wanted: string) =>
      wanted.toLowerCase() === scheme ? "(min-width: 0px)" : "(min-width: 9999999px)");
    return !/\b(?:not|or)\b/i.test(part) && replaced.includes("(min-width: 9999999px)") ? "not all" : replaced;
  }).join(", ");
}

/* A palette for both schemes that needs no prefers-color-scheme block. */
const SCHEME_SWITCH = /light-dark\(|\[\s*data-theme|color-scheme\s*:[^;}]*\b(?:light\b[^;}]*\bdark|dark\b[^;}]*\blight)\b/i;
const SCHEME_BLOCK = /@media[^{};]*prefers-color-scheme[^{};]*\{/gi;
const PAINTED = /(?:^|[^\w-])(?:color|background(?:-color)?)\s*:\s*([^;}]+)/gi;
/* Values that paint nothing of the page's own: keywords, and the browser's colours, which follow the scheme. */
const SCHEME_NEUTRAL = /^(?:transparent|inherit|initial|unset|revert|revert-layer|currentcolor|none|canvas|canvastext|linktext|visitedtext|activetext|buttonface|buttontext|buttonborder|field|fieldtext|highlight|highlighttext|selecteditem|selecteditemtext|mark|marktext|graytext|accentcolor|accentcolortext)$/i;
/* A declaration that can carry a colour: its property, then its value. */
const COLOURED = /(?:^|[^\w-])(color|background(?:-color|-image)?|border(?:-(?:top|right|bottom|left|block|inline)(?:-start|-end)?)?(?:-color)?|outline(?:-color)?|box-shadow|text-shadow|fill|stroke|caret-color|accent-color|text-decoration(?:-color)?|column-rule(?:-color)?|stop-color|flood-color)\s*:\s*([^;}]+)/gi;
const DEFINED = /(?:^|[^\w-])(--[\w-]+)\s*:\s*([^;}]+)/g;
const NAMED_COLOUR = "aliceblue|antiquewhite|aqua|aquamarine|azure|beige|bisque|black|blanchedalmond|blue|blueviolet|brown|burlywood|cadetblue|chartreuse|chocolate|coral|cornflowerblue|cornsilk|crimson|cyan|darkblue|darkcyan|darkgoldenrod|darkgray|darkgreen|darkgrey|darkkhaki|darkmagenta|darkolivegreen|darkorange|darkorchid|darkred|darksalmon|darkseagreen|darkslateblue|darkslategray|darkslategrey|darkturquoise|darkviolet|deeppink|deepskyblue|dimgray|dimgrey|dodgerblue|firebrick|floralwhite|forestgreen|fuchsia|gainsboro|ghostwhite|gold|goldenrod|gray|green|greenyellow|grey|honeydew|hotpink|indianred|indigo|ivory|khaki|lavender|lavenderblush|lawngreen|lemonchiffon|lightblue|lightcoral|lightcyan|lightgoldenrodyellow|lightgray|lightgreen|lightgrey|lightpink|lightsalmon|lightseagreen|lightskyblue|lightslategray|lightslategrey|lightsteelblue|lightyellow|lime|limegreen|linen|magenta|maroon|mediumaquamarine|mediumblue|mediumorchid|mediumpurple|mediumseagreen|mediumslateblue|mediumspringgreen|mediumturquoise|mediumvioletred|midnightblue|mintcream|mistyrose|moccasin|navajowhite|navy|oldlace|olive|olivedrab|orange|orangered|orchid|palegoldenrod|palegreen|paleturquoise|palevioletred|papayawhip|peachpuff|peru|pink|plum|powderblue|purple|rebeccapurple|red|rosybrown|royalblue|saddlebrown|salmon|sandybrown|seagreen|seashell|sienna|silver|skyblue|slateblue|slategray|slategrey|snow|springgreen|steelblue|tan|teal|thistle|tomato|turquoise|violet|wheat|white|whitesmoke|yellow|yellowgreen";
const SYSTEM_COLOUR = "canvas|canvastext|linktext|visitedtext|activetext|buttonface|buttontext|buttonborder|field|fieldtext|highlight|highlighttext|selecteditem|selecteditemtext|mark|marktext|graytext|accentcolor|accentcolortext";
/* A colour written out: hex, a colour function, a named colour or one of the browser's. Not
   currentColor or transparent, nor a width, a line style or a position. */
const COLOUR = new RegExp(`#[0-9a-f]{3,8}(?![\\w-])|(?<![\\w-])(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix)\\(|(?<![\\w-])(?:${NAMED_COLOUR}|${SYSTEM_COLOUR})(?![\\w(-])`, "i");
/* Values that take a text or ground colour away, back to what is behind it or the browser's own. */
const CLEARED = /^(?:transparent|none|inherit|initial|unset|revert|revert-layer|currentcolor)$/i;
const TEXT_OR_GROUND = /^(?:color|background(?:-color)?)$/i;
const uncommented = (css: string) => css.replace(/\/\*[\s\S]*?\*\//g, "");
const referenced = (value: string) => Array.from(value.matchAll(/var\(\s*(--[\w-]+)/g), (use) => use[1]);
/* Whether the page fixes a text or ground colour of its own, which the browser's defaults must go with. */
const paints = (css: string) => Array.from(css.matchAll(PAINTED)).some((declared) => !SCHEME_NEUTRAL.test(declared[1].replace(/!\s*important/i, "").trim()));

/* A value that is only widths and line styles: no colour, nor a colour's parts (bare numbers). */
const GEOMETRY = /^\s*(?:(?:[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:px|r?em|ex|ch|vw|vh|vmin|vmax|pt|pc|cm|mm|in|q)|thin|medium|thick|solid|dashed|dotted|double|groove|ridge|inset|outset)\s*)+$/i;
const bare = (value: string) => value.replace(/url\([^)]*\)/gi, "").replace(/(["'])(?:\\.|(?!\1).)*\1/g, "");
/* Whether a value names a colour, or reads a custom property that may hold one, whole or in parts
   (rgb(var(--surface))). A picture's address and quoted text name none, nor does a custom
   property that only ever holds widths (`geometry`). */
const namesColour = (value: string, geometry: Set<string>) => referenced(bare(value)).some((name) => !geometry.has(name)) || COLOUR.test(bare(value));

/* The custom properties that only ever hold widths and line styles. */
function geometryProperties(css: string): Set<string> {
  const only = new Map<string, boolean>();
  for (const definition of css.matchAll(DEFINED)) {
    only.set(definition[1], (only.get(definition[1]) ?? true) && GEOMETRY.test(definition[2].replace(/!\s*important/i, "")));
  }
  return new Set(Array.from(only).filter(([, widths]) => widths).map(([name]) => name));
}

/* The custom properties a colour reads, directly or through another custom property. */
function colourProperties(css: string): Set<string> {
  const read = new Set(Array.from(css.matchAll(COLOURED)).flatMap((declared) => referenced(declared[2])));
  const defined = Array.from(css.matchAll(DEFINED), (definition) => [definition[1], referenced(definition[2])] as const);
  for (let grew = true; grew;) {
    grew = false;
    for (const [name, inner] of defined) {
      if (!read.has(name)) continue;
      for (const other of inner) if (!read.has(other)) { read.add(other); grew = true; }
    }
  }
  return read;
}

/* Whether rules under a scheme condition may change the palette: a declaration there names a
   colour (the browser's Canvas too) or reads a custom property, or clears the text or ground
   colour, or a custom property a colour reads is given another value, whatever it is (a whole
   colour, its parts, transparent). A new border width around currentColor, or through a custom
   property that only holds widths, does not; nor another picture, nor new spacing.
   A colour named there counts even when it repeats the one the element already has: telling that
   apart takes the cascade, which the page's text does not give. Such a page gets the app's
   color-scheme, as every page did before this check. */
const repaints = (css: string, read: Set<string>, geometry: Set<string>) =>
  Array.from(css.matchAll(COLOURED)).some((declared) => {
    const value = declared[2].replace(/!\s*important/i, "").trim();
    return namesColour(value, geometry) || (TEXT_OR_GROUND.test(declared[1]) && CLEARED.test(value));
  }) || Array.from(css.matchAll(DEFINED)).some((definition) => read.has(definition[1]) && !geometry.has(definition[1]));

/* The rules inside each @media block that asks for a scheme. */
function schemeBlocks(css: string): string[] {
  return Array.from(css.matchAll(SCHEME_BLOCK), (rule) => {
    const start = rule.index + rule[0].length;
    let end = start;
    for (let depth = 1; end < css.length && depth; end++) depth += css[end] === "{" ? 1 : css[end] === "}" ? -1 : 0;
    return css.slice(start, end);
  });
}

/* Whether the page paints colours of its own and has no light/dark variant of them: it was written
   for one scheme. The app's color-scheme would only swap the browser's defaults under it (canvas,
   text, links, controls), white text on the page's own white card, so such a page keeps its scheme.
   Only a second palette counts as a variant: a prefers-color-scheme condition that picks a picture,
   or that a script asks about, leaves the page's colours as they are.
   Read from the page's text as it was written (so before forceScheme rewrites its media), which
   answers for a parsed document too; a choice group's inline styles are the app's own
   (InlineChoices) and don't count. The shell's page script (src-tauri/src/visual_theme.js) decides
   the same way. */
export function paintsOneScheme(doc: Document): boolean {
  const sheets = Array.from(doc.querySelectorAll("style"), (style) => ({ media: style.getAttribute("media") ?? "", css: uncommented(style.textContent ?? "") }));
  const css = [
    ...sheets.map((sheet) => sheet.css),
    ...Array.from(doc.querySelectorAll("[style]")).filter((element) => !element.closest("fieldset[data-choice]"))
      .map((element) => element.getAttribute("style") ?? ""),
    ...Array.from(doc.querySelectorAll('meta[name="color-scheme" i]'), (meta) => `color-scheme:${meta.getAttribute("content") ?? ""}`),
  ].join(";");
  // Only a sheet holds @media blocks: a style attribute is declarations, whatever its values spell.
  const conditional = [...sheets.flatMap((sheet) => schemeBlocks(sheet.css)),
    ...sheets.filter((sheet) => /prefers-color-scheme/i.test(sheet.media)).map((sheet) => sheet.css)];
  const read = colourProperties(css);
  const geometry = geometryProperties(css);
  if (SCHEME_SWITCH.test(css) || conditional.some((rules) => repaints(rules, read, geometry))) return false;
  return paints(css);
}

/* Make the document's own prefers-color-scheme conditions, data-theme and color-scheme answer
   `scheme`. Returns the undo. A page written for one scheme keeps its color-scheme (paintsOneScheme). */
export function forceScheme(doc: Document, scheme: ColorScheme): () => void {
  const undo: (() => void)[] = [];
  const oneScheme = paintsOneScheme(doc);
  const rewrite = (media: MediaList | null | undefined) => {
    const text = media?.mediaText ?? "";
    if (!media || !/prefers-color-scheme/i.test(text)) return;
    media.mediaText = rewriteSchemeMedia(text, scheme);
    undo.push(() => { media.mediaText = text; });
  };
  const visit = (rules: CSSRuleList) => {
    for (const rule of Array.from(rules)) {
      rewrite((rule as CSSMediaRule).media);
      if ("cssRules" in rule) visit((rule as CSSGroupingRule).cssRules);
    }
  };
  for (const sheet of Array.from(doc.styleSheets)) {
    rewrite(sheet.media);
    try { visit(sheet.cssRules); } catch { /* a sheet the frame can't read has nothing to rewrite */ }
  }
  for (const el of Array.from(doc.querySelectorAll("source[media], link[media], style[media]"))) {
    const text = el.getAttribute("media") ?? "";
    if (!/prefers-color-scheme/i.test(text)) continue;
    el.setAttribute("media", rewriteSchemeMedia(text, scheme));
    undo.push(() => { el.setAttribute("media", text); });
  }
  const rootEl = doc.documentElement as HTMLElement | null;
  if (rootEl) {
    const priorTheme = rootEl.getAttribute("data-theme");
    rootEl.setAttribute("data-theme", scheme);
    undo.push(() => priorTheme === null ? rootEl.removeAttribute("data-theme") : rootEl.setAttribute("data-theme", priorTheme));
  }
  if (rootEl && !oneScheme) {
    const root = rootEl.style;
    const prior = root?.getPropertyValue("color-scheme") ?? "";
    const priorPriority = root?.getPropertyPriority("color-scheme") ?? "";
    root?.setProperty("color-scheme", scheme, "important");
    undo.push(() => prior ? root.setProperty("color-scheme", prior, priorPriority) : root.removeProperty("color-scheme"));
  }
  return () => { for (const step of undo.reverse()) step(); };
}

const values = (style: ReturnType<StyleReader>, list: string[]): Captured =>
  Object.fromEntries(list.map((name) => [name, style.getPropertyValue(name).trim()]));

/* Whether an element takes part in the page's layout (an SVG shape inside a drawing doesn't). */
const laidOut = (element: Element) => element.namespaceURI !== SVG || element.localName === "svg";

/* An element and its ::before and ::after. */
function capture(element: Element, read: StyleReader): Captured[] {
  const paint = element.namespaceURI !== SVG ? [] : element.localName === "stop" ? STOP : PAINT;
  const parts = [values(read(element), [...TEXT, ...BOX, ...paint, ...(laidOut(element) ? [...LAYOUT, ...SIZED] : [])])];
  for (const pseudo of ["::before", "::after"]) {
    const style = read(element, pseudo);
    const content = style.getPropertyValue("content").trim();
    parts.push(QUOTED.test(content) ? { content, ...values(style, [...TEXT, "background-color"]) } : { content: "none" });
  }
  return parts;
}

/* What `value` names if it is a reference to an element of `doc` itself (url(#id)), else null. */
export function localReference(value: string | undefined, doc: Document): string | null {
  const target = /^url\(\s*(["']?)([^"'()\s]*)\1\s*\)$/.exec(value ?? "")?.[2];
  if (!target) return null;
  const hash = target.indexOf("#");
  const before = target.slice(0, hash);
  const id = target.slice(hash + 1);
  if (hash < 0 || (before && before !== doc.URL && before !== doc.baseURI) || !/^[A-Za-z_][\w-]*$/.test(id)) return null;
  return id;
}

/* The declarations to write for one element or pseudo-element. */
function declarations(tag: string, captured: Captured, includeInitial = false): string {
  const omitted = new Set<string>();
  for (const side of SIDES) {
    const style = `border-${side}-style`;
    if (!UA_BOXED.has(tag) && (!captured[style] || captured[style] === "none" || captured[style] === "hidden")) {
      for (const part of ["style", "width", "color"]) omitted.add(`border-${side}-${part}`);
    }
  }
  const out: string[] = [];
  for (const [name, value] of Object.entries(captured)) {
    if (omitted.has(name) || !value || FETCHES.test(value)
      || (name === "background-image" && !/gradient\(/.test(value))
      || (name === "content" && value !== "none" && !QUOTED.test(value))) continue;
    const initial = includeInitial || (UA_BOXED.has(tag) && name !== "content") ? undefined : INITIAL[name];
    if (!initial?.includes(value)) out.push(`${name}:${value}`);
  }
  return out.join(";");
}

/* Remove the declarations the captured values replace from a declaration block. */
function strip(style: CSSStyleDeclaration | undefined, preserved?: ReadonlySet<string>) {
  if (!style) return;
  const replaced = (name: string) => REPLACED.has(name)
    && !preserved?.has(name) && !SHORTHANDS[name]?.some((part) => preserved?.has(part));
  for (let i = style.length - 1; i >= 0; i--) if (replaced(style.item(i))) style.removeProperty(style.item(i));
  for (const name of REPLACED) if (replaced(name)) style.removeProperty(name);
}

const unconditionallyOn = (media: string) => /(?:^|,)\s*(?:all|screen)\s*(?:,|$)/i.test(media);

// Keep in sync with WIDTH_MEDIA in visual_export.py. Use only CSS whitespace.
const MEDIA_SPACE = "[ \\t\\r\\n\\f]";
const WIDTH_FEATURE = `\\(${MEDIA_SPACE}*((?:min|max)-width)${MEDIA_SPACE}*:${MEDIA_SPACE}*((?:[0-9]*\\.)?[0-9]+)(px|em|rem)${MEDIA_SPACE}*\\)`;
const WIDTH_MEDIA = new RegExp(`^@media(?:${MEDIA_SPACE}+(screen)${MEDIA_SPACE}+and${MEDIA_SPACE}+|${MEDIA_SPACE}*)`
  + `${WIDTH_FEATURE}(?:${MEDIA_SPACE}+and${MEDIA_SPACE}+${WIDTH_FEATURE})?${MEDIA_SPACE}*(?![\\s\\S])`, "i");

function widthMedia(header: string): string {
  const match = WIDTH_MEDIA.exec(header.toLowerCase());
  if (!match) return "";
  const [, screen, first, length, unit, second, end, endUnit] = match;
  if (first === second) return "";
  const number = (value: string) => value.replace(/^0+(?=\d)/, "").replace(/^\./, "0.")
    .replace(/(\.\d*?)0+$/, "$1").replace(/\.$/, "");
  return `${screen ? "screen and " : ""}(${first}:${number(length)}${unit})${second ? ` and (${second}:${number(end)}${endUnit})` : ""}`;
}

/* Check authored conditions before CSSOM can normalise escapes, comments or range syntax.
   Scan rule boundaries without interpreting strings, comments or escaped delimiters. */
function snapshotSource(css: string): { css: string; widths: Set<string> } {
  const widths = new Set<string>();
  let start = 0, depth = 0, parens = 0, copied = 0, out = "";
  let drop = false;
  for (const token of css.matchAll(/\/\*[\s\S]*?(?:\*\/|$)|"(?:\\[\s\S]|[^"\\])*(?:"|$)|'(?:\\[\s\S]|[^'\\])*(?:'|$)|\\[\s\S]|[{}();]/g)) {
    const end = token.index + 1;
    switch (token[0]) {
      case "{":
        if (depth++ === 0) {
          const header = css.slice(start, token.index).replace(/^(?:[ \t\r\n\f]|\/\*[\s\S]*?\*\/)+/, "");
          const scheme = /^@media(?=[ \t\r\n\f(])/i.test(header) && SINGLE_SCHEME_QUERY.test(header.slice(6));
          const width = widthMedia(header);
          if (width) widths.add(width);
          drop = header.startsWith("@") && !scheme && !width;
        }
        break;
      case "}":
        if (depth && --depth === 0) {
          if (drop) {
            out += css.slice(copied, start);
            copied = end;
          }
          start = end;
          parens = 0;
        }
        break;
      case "(": if (!depth) parens++; break;
      case ")": if (!depth && parens) parens--; break;
      case ";": if (!depth && !parens) start = end; break;
    }
  }
  return { css: out + css.slice(copied), widths };
}

/* Keep flat rules and width groups, and lift the selected scheme's flat rules. */
function stripRules(rules: CSSRuleList, scheme: ColorScheme, preserved: (selector: string) => ReadonlySet<string> | undefined,
  media = true): string {
  return Array.from(rules).flatMap((rule) => {
    const { selectorText, style } = rule as CSSStyleRule;
    if (typeof selectorText === "string" && style) {
      if ((rule as CSSStyleRule & { cssRules?: CSSRuleList }).cssRules?.length) return [];
      strip(style, preserved(selectorText));
      return [rule.cssText];
    }
    const group = rule as CSSMediaRule;
    if (!media || !group.media || !group.cssRules) return [];
    const query = group.media.mediaText;
    const width = widthMedia(`@media ${query}`);
    if (width) {
      const body = keptCss(group.cssRules, undefined, true);
      return body ? [`@media ${width}{${body}}`] : [];
    }
    return SINGLE_SCHEME_QUERY.test(query) && unconditionallyOn(rewriteSchemeMedia(query, scheme))
      ? [stripRules(group.cssRules, scheme, preserved, false)] : [];
  }).join("\n");
}

/* Whether visual_export.py keeps a value (its value rules: no url(), escapes or unlisted functions). */
function keptValue(value: string): boolean {
  if (/url\s*\(/i.test(value)) return false;
  const plain = value.replace(/"[^"'\\<>@;{}\r\n]*"|'[^"'\\<>@;{}\r\n]*'/g, "_");
  return /^[\w\s#.,%+\-/*()]+$/.test(plain) && Array.from(plain.matchAll(/([\w-]+)\s*\(/g)).every((call) => KEPT_FUNCTIONS.has(call[1].toLowerCase()));
}

function keptDeclarations(style: CSSStyleDeclaration, pseudo = false): string {
  const kept: string[] = [];
  for (let i = 0; i < style.length; i++) {
    const name = style.item(i);
    const value = style.getPropertyValue(name).trim();
    const priority = style.getPropertyPriority(name);
    const content = pseudo && name === "content" && !priority
      && (value === "none" || /^(?:"[^"'\\<>@;{}\r\n]*"|'[^"'\\<>@;{}\r\n]*')$/.test(value));
    if (content || (KEPT.has(name) && value && keptValue(value))) kept.push(`${name}:${value}${priority ? " !important" : ""}`);
  }
  return kept.join(";");
}

/* The layout part of the page's own CSS that the export keeps. */
function keptCss(rules: CSSRuleList, onWidthRule?: (selector: string, declarations: string) => void,
  inWidth = false, baseRule?: (selector: string, body: string) => string): string {
  let out = "";
  for (const rule of Array.from(rules)) {
    const { selectorText, style } = rule as CSSStyleRule;
    if (typeof selectorText === "string" && style) {
      if ((rule as CSSStyleRule & { cssRules?: CSSRuleList }).cssRules?.length) continue;
      const plain = selectorText.replace(PSEUDO_ELEMENT, "");
      const body = keptDeclarations(style, plain !== selectorText);
      if (body && FLAT.test(plain)) {
        out += !inWidth && baseRule ? baseRule(selectorText, body) : `${selectorText}{${body}}`;
        if (inWidth) onWidthRule?.(selectorText, body);
      }
    } else if (!inWidth) {
      const group = rule as CSSMediaRule;
      const width = group.cssRules && widthMedia(`@media ${group.media?.mediaText ?? ""}`);
      const body = width ? keptCss(group.cssRules, onWidthRule, true) : "";
      if (body) out += `@media ${width}{${body}}`;
    }
  }
  return out;
}

/* Expand only shorthands affected by a fallback. Otherwise omitting, for example, a padding
   reset would also discard the sides the original base still supplies. */
function baseDeclarations(body: string, exclusions: ReadonlyMap<string, string>, scratch: CSSStyleDeclaration): string[] {
  if (!body) return [];
  return body.split(";").flatMap((declaration) => {
    const name = declaration.split(":", 1)[0];
    const parts = SHORTHANDS[name];
    if (!parts?.some((part) => exclusions.has(part))) return [declaration];
    scratch.cssText = declaration;
    const expanded = parts.flatMap((part) => {
      const value = scratch.getPropertyValue(part);
      return value ? [`${part}:${value}${declaration.endsWith(" !important") ? " !important" : ""}`] : [];
    });
    return expanded.length ? expanded : [declaration];
  });
}

function withoutWidthRules<T>(styles: HTMLStyleElement[], read: () => T,
  sources?: ReturnType<typeof snapshotSource>[]): T {
  const widths = styles.flatMap((sheet, i) => {
    if (!sheet.sheet || (sources && !sources[i].widths.size)) return [];
    return Array.from(sheet.sheet.cssRules).flatMap((rule) => {
      const group = rule as CSSMediaRule;
      const query = group.media?.mediaText;
      if (!query || !group.cssRules) return [];
      const width = widthMedia(`@media ${query}`);
      return width && (!sources || sources[i].widths.has(width)) ? [{ media: group.media, query }] : [];
    });
  });
  try {
    for (const { media } of widths) media.mediaText = "not all";
    return read();
  } finally {
    for (const { media, query } of widths) media.mediaText = query;
  }
}

function ruleTarget(selector: string) {
  const trimmed = selector.trim();
  const pseudo = /::?(before|after)$/.exec(trimmed);
  const subject = pseudo ? trimmed.slice(0, pseudo.index) : trimmed;
  return {
    target: !subject || /[\s>+~]$/.test(subject) ? `${subject}*` : subject,
    tail: pseudo?.[0] ?? "",
    part: !pseudo ? 0 : pseudo[1] === "before" ? 1 : 2,
  };
}

function forRuleTargets(doc: Document, selectors: string, visit: (element: Element, part: number) => void) {
  for (const selector of selectors.split(",")) {
    const { target, part } = ruleTarget(selector);
    let matching: NodeListOf<Element>;
    try { matching = doc.querySelectorAll(target); } catch { continue; }
    for (const element of matching) visit(element, part);
  }
}

function widthProperties(doc: Document, rules: CSSRuleList, properties: Map<Element, Set<string>[]>) {
  keptCss(rules, (selectors, body) => {
    const names = body.split(";").flatMap((declaration) => {
      const name = declaration.split(":", 1)[0];
      return [name, ...(SHORTHANDS[name] ?? [])];
    });
    forRuleTargets(doc, selectors, (element, part) => {
      const parts = properties.get(element) ?? [new Set<string>(), new Set<string>(), new Set<string>()];
      for (const name of names) parts[part].add(name);
      properties.set(element, parts);
    });
  });
}

/* A zero-specificity exclusion keeps each unaffected element's original selector and cascade. */
function excludeBaseRules(doc: Document, styles: HTMLStyleElement[], elements: Element[],
  exclusions: ReadonlyMap<string, string>[]) {
  const scratch = doc.createElement("span").style;
  const baseRule = (selectors: string, body: string) => {
    const properties = body.split(";").flatMap((decl) => {
      const name = decl.split(":", 1)[0];
      return [name, ...(SHORTHANDS[name] ?? [])];
    });
    if (!properties.some((name) => exclusions.some((scope) => scope.has(name)))) return `${selectors}{${body}}`;
    return selectors.split(",").map((selector) => {
      const { target, tail, part } = ruleTarget(selector);
      const relevant = new Map<string, string>();
      forRuleTargets(doc, selector, (element) => {
        for (const name of properties) {
          const skip = exclusions[part].get(name);
          if (skip && element.classList.contains(skip)) relevant.set(name, skip);
        }
      });
      if (!relevant.size) return `${target}${tail}{${body}}`;
      const compiled: { selector: string; declarations: string[] }[] = [];
      for (const declaration of baseDeclarations(body, relevant, scratch)) {
        const skip = relevant.get(declaration.split(":", 1)[0]);
        const qualifier = skip ? `:not(:where(.${skip}))` : "";
        const subject = `${target}${qualifier}${tail}`;
        const last = compiled.at(-1);
        if (last?.selector === subject) last.declarations.push(declaration);
        else compiled.push({ selector: subject, declarations: [declaration] });
      }
      return compiled.map((rule) => `${rule.selector}{${rule.declarations.join(";")}}`).join("");
    }).join("");
  };
  for (const sheet of styles) {
    if (sheet.isConnected && sheet.sheet) sheet.textContent = keptCss(sheet.sheet.cssRules, undefined, false, baseRule);
  }
  for (const element of elements) {
    const style = (element as HTMLElement).style;
    if (!style?.length) continue;
    const blocked = new Map([...exclusions[0]].filter(([, nameClass]) => element.classList.contains(nameClass)));
    if (!blocked.size) continue;
    const declared = baseDeclarations(keptDeclarations(style), blocked, scratch)
      .filter((declaration) => !blocked.has(declaration.split(":", 1)[0])).join(";");
    if (declared) element.setAttribute("style", declared);
    else element.removeAttribute("style");
  }
}

/* SVG paint and markers that point at the page's own #id become attributes (CSS can't carry them
   through the sanitiser); another document's reference is dropped. */
function settleReferences(element: Element, captured: Captured) {
  for (const name of REFERENCES) {
    const value = captured[name];
    const id = localReference(value, element.ownerDocument);
    if (id) {
      element.setAttribute(name, `url(#${id})`);
      delete captured[name];
    } else if (value && /url\s*\(/i.test(element.getAttribute(name) ?? "")) {
      element.removeAttribute(name);
    }
  }
}

/* One class per distinct set of declarations (the element, ::before, ::after). */
function classFor(classes: Map<string, string>, prefix: string, parts: string[], rules: string[]): string {
  const key = JSON.stringify(parts);
  let name = classes.get(key);
  if (!name) {
    name = `${prefix}${classes.size}`;
    classes.set(key, name);
    parts.forEach((body, i) => {
      const selector = (prefix === "brindle-w" ? `:where(.${name})` : `.${name}`) + ["", "::before", "::after"][i];
      if (body) rules.push(`${selector}{${body}}`);
    });
  }
  return name;
}

type Width = "narrow" | "wide" | "viewed";
type SnapshotPresentation = {
  paint?(doc: Document): void;
  replace?(doc: Document): ReadonlyMap<Element, Element>;
};

/* Computed grid columns are used track widths. Keep the viewed proportions for tracks that
   change with the viewport and preserve fixed tracks when they match at every probe. */
function responsiveColumns(measured: string[]): string {
  // The export's CSS allowlist drops line names.
  const tracks = measured.map((value) => value.replace(/\[[^\]]*\]/g, "").trim().split(/\s+/));
  const [viewed] = tracks;
  if (!viewed.every((track) => /^(?:\d*\.)?\d+px$/.test(track))) return measured[0];
  const sameCount = tracks.every((probe) => probe.length === viewed.length);
  return viewed.map((track, index) => sameCount && tracks.every((probe) => probe[index] === track)
    ? track : `minmax(0, ${track.slice(0, -2)}fr)`).join(" ");
}

/* Write each element's computed presentation and layout as literal classes, remove the page's
   own declarations of those properties, and return the document's HTML. The caller can update
   app-owned colours after the scheme is forced and replace elements
   between capture and rehearsal, when their new tags can be measured against the originals.

   Sized values (margins, padding, offsets, grid columns) keep the page's own declarations, which
   still work at any width. To know where those don't survive the sanitiser (a selector or a var()
   it refuses), the export is rehearsed: with only what visual_export.py keeps, plus the classes
   written here, each sized value is measured again at the viewed width and (with `resize`) at a
   narrower and a wider frame. A lost value becomes a literal. When authored width rules control
   that property, the literal supplies the base value at zero specificity. */
export function inlineStyles(doc: Document, scheme: ColorScheme, read: StyleReader = (element, pseudo) => doc.defaultView!.getComputedStyle(element, pseudo),
  resize?: (width: Width) => void, presentation?: SnapshotPresentation): string {
  const elements = [doc.documentElement, ...(doc.body ? [doc.body, ...Array.from(doc.body.querySelectorAll("*"))] : [])]
    .filter((element) => !NOT_STYLED.has(element.localName));
  const styles = Array.from(doc.querySelectorAll("style"));
  const sources = styles.map((sheet) => snapshotSource(sheet.textContent ?? ""));
  const probes: Width[] = resize ? ["viewed", "narrow", "wide"] : ["viewed"];
  const dimensions = ["width", "height"];
  const measure = (nodes: Element[], properties: string[]) => probes.map((width) => {
    if (width !== "viewed") resize!(width);
    try {
      return nodes.map((element) => element.isConnected && laidOut(element) ? values(read(element), properties) : null);
    } finally { if (width !== "viewed") resize!("viewed"); }
  });
  const undo = forceScheme(doc, scheme);
  let seen: Captured[][];
  let page: ReturnType<typeof measure>;
  let base: Captured[][];
  let basePage: ReturnType<typeof measure>;
  try {
    presentation?.paint?.(doc);
    seen = elements.map((element) => capture(element, read));
    page = measure(elements, presentation?.replace ? [...SIZED, ...dimensions] : SIZED);
    const hasWidths = sources.some(({ widths }) => widths.size);
    // Read the defaults even when the capture itself is inside a breakpoint.
    [base, basePage] = hasWidths ? withoutWidthRules(styles, () => [
      elements.map((element) => capture(element, read)),
      measure(elements, presentation?.replace ? [...SIZED, ...dimensions] : SIZED),
    ], sources) : [seen, page];
    const root = seen[0][0];
    const body = seen[1]?.[0];
    const transparent = (part?: Captured) => !part?.["background-color"] || INITIAL["background-color"].includes(part["background-color"]);
    // The sanitiser drops color-scheme. Materialise the browser's canvas when the page leaves
    // it exposed, while allowing a painted body to keep supplying the canvas as usual.
    if (transparent(root) && transparent(body) && !/gradient\(/.test(body?.["background-image"] ?? "")) {
      const probe = doc.createElement("span");
      probe.style.cssText = "all:initial!important;color-scheme:inherit!important;background-color:Canvas!important";
      doc.documentElement.append(probe);
      try {
        const canvas = read(probe).getPropertyValue("background-color");
        const dark = read(doc.documentElement).getPropertyValue("color-scheme").trim() === "dark";
        root["background-color"] = /^(?:rgb|color)\(/i.test(canvas) ? canvas : dark ? "#121212" : "#fff";
      } finally { probe.remove(); }
    }
  } finally { undo(); }

  const classes = new Map<string, string>();
  const rules: string[] = [];
  const fallbacks = new Map<string, string>();
  const fallbackRules: string[] = [];
  const responsive = new Map<Element, Set<string>[]>();
  const fallbackProperties = new Map<Element, string[][]>();
  for (const [i, sheet] of styles.entries()) {
    try {
      const media = sheet.getAttribute("media") ?? "";
      const themed = /prefers-color-scheme/i.test(media);
      if (sources[i].css !== sheet.textContent) sheet.textContent = sources[i].css;
      if (themed && !unconditionallyOn(rewriteSchemeMedia(media, scheme))) sheet.textContent = "";
      sheet.removeAttribute("media");
      if (sources[i].widths.size && sheet.sheet) widthProperties(doc, sheet.sheet.cssRules, responsive);
    } catch { sheet.remove(); }
  }
  const preserved = (selector: string) => {
    if (!responsive.size || !FLAT.test(selector.replace(PSEUDO_ELEMENT, ""))) return undefined;
    const names = new Set<string>();
    forRuleTargets(doc, selector, (element, part) => {
      for (const name of responsive.get(element)?.[part] ?? []) names.add(name);
    });
    return names;
  };
  for (const sheet of styles) {
    try { sheet.textContent = sheet.isConnected && sheet.sheet ? stripRules(sheet.sheet.cssRules, scheme, preserved) : ""; }
    catch { sheet.remove(); }
  }
  elements.forEach((element, index) => {
    const controlled = responsive.get(element);
    const unsized = (captured: Captured, part: number, fallback: boolean) => Object.fromEntries(
      Object.entries(captured).filter(([name]) => !SIZED.includes(name) && Boolean(controlled?.[part].has(name)) === fallback));
    const parts = seen[index].map((captured, part) => unsized(captured, part, false));
    if (element.namespaceURI === SVG) settleReferences(element, parts[0]);
    element.classList.add(classFor(classes, "brindle-s", parts.map((part) => declarations(element.localName, part)), rules));
    if (controlled) {
      const defaults = base[index].map((captured, part) => declarations(element.localName, unsized(captured, part, true), true));
      if (defaults.some(Boolean)) {
        fallbackProperties.set(element, defaults.map((body) => body.split(";").filter(Boolean).map((decl) => decl.split(":", 1)[0])));
        element.classList.add(classFor(fallbacks, "brindle-w", defaults, fallbackRules));
      }
    }
  });
  for (const element of elements) {
    strip((element as HTMLElement).style, responsive.get(element)?.[0]);
    if (element.getAttribute("style")?.trim() === "") element.removeAttribute("style");
  }
  const generated = doc.createElement("style");
  generated.textContent = rules.join("");
  (doc.head ?? doc.documentElement).append(generated);
  const fallback = doc.createElement("style");
  fallback.textContent = fallbackRules.join("");
  // Zero specificity ties a universal selector, so authored rules must also come later.
  (doc.head ?? doc.documentElement).prepend(fallback);

  // Rehearse with the exported markup and only what the sanitiser keeps of the CSS.
  const replacements = presentation?.replace?.(doc);
  const rendered = elements.map((element) => replacements?.get(element) ?? element);
  const kept = styles.map((sheet) => sheet.textContent);
  const inline = rendered.map((element) => element.getAttribute("style"));
  if (replacements) responsive.clear();
  for (const sheet of styles) {
    if (replacements && sheet.isConnected && sheet.sheet) widthProperties(doc, sheet.sheet.cssRules, responsive);
    sheet.textContent = sheet.isConnected && sheet.sheet ? keptCss(sheet.sheet.cssRules) : "";
  }
  for (const element of rendered) {
    const declared = (element as HTMLElement).style ? keptDeclarations((element as HTMLElement).style) : "";
    if (declared) element.setAttribute("style", declared);
    else element.removeAttribute("style");
  }
  const literals = new Map<string, string>();
  const exclusions = [new Map<string, string>(), new Map<string, string>(), new Map<string, string>()];
  let exclusionCount = 0;
  const excludeBase = (element: Element, part: number, name: string) => {
    const scope = exclusions[part];
    let nameClass = scope.get(name);
    if (!nameClass) {
      nameClass = `brindle-o${exclusionCount++}`;
      scope.set(name, nameClass);
    }
    element.classList.add(nameClass);
  };
  const writeLiterals = (element: Element, index: number, names: string[]) => {
    if (!names.length) return;
    const controlled = responsive.get(element)?.[0];
    const strong: string[] = [];
    const weak: string[] = [];
    for (const name of names) {
      const responsiveName = controlled?.has(name) || (name === "height" && controlled?.has("min-height"));
      const source = responsiveName ? basePage : page;
      const value = name === "grid-template-columns"
        ? responsiveColumns(source.map((probe) => probe[index]?.[name] ?? ""))
        : source[0][index]?.[name];
      if (!value || !keptValue(value)) continue;
      const property = name === "height" && !controlled?.has("height") ? "min-height" : name;
      if (responsiveName) {
        weak.push(`${property}:${value}`);
        excludeBase(element, 0, property);
      } else strong.push(`${property}:${value} !important`);
    }
    if (strong.length) element.classList.add(classFor(literals, "brindle-z", [strong.join(";")], rules));
    if (weak.length) element.classList.add(classFor(fallbacks, "brindle-w", [weak.join(";")], fallbackRules));
  };
  try {
    const exported = measure(rendered, SIZED);
    const exportedBase = responsive.size ? withoutWidthRules(styles, () => {
      rendered.forEach((element, index) => {
        if (!element.isConnected) return;
        fallbackProperties.get(elements[index])?.forEach((names, part) => {
          if (!names.length) return;
          const actual = read(element, [undefined, "::before", "::after"][part]);
          for (const name of names) {
            if (actual.getPropertyValue(name).trim() !== base[index][part][name]) excludeBase(element, part, name);
          }
        });
      });
      return measure(rendered, SIZED);
    }) : exported;
    rendered.forEach((element, index) => {
      if (!element.isConnected) return;
      const controlled = responsive.get(element)?.[0];
      writeLiterals(element, index, SIZED.filter((name) => probes.some((_, p) => controlled?.has(name)
        ? basePage[p][index]?.[name] !== exportedBase[p][index]?.[name]
        : page[p][index]?.[name] !== exported[p][index]?.[name])));
    });

    const replaced = rendered.flatMap((element, index) =>
      element !== elements[index] && element.isConnected ? [{ element, index }] : []);
    if (replaced.length) {
      // Lost spacing can affect a replacement's used width and height. Measure with that spacing
      // restored, and leave dimensions that move with the viewport to the replacement's layout.
      generated.textContent = rules.join("");
      fallback.textContent = fallbackRules.join("");
      if (exclusionCount) excludeBaseRules(doc, styles, rendered, exclusions);
      const resized = measure(replaced.map(({ element }) => element), dimensions);
      replaced.forEach(({ element, index }, i) => {
        writeLiterals(element, index, dimensions.filter((name) =>
          probes.every((width, p) => width === "viewed" || page[p][index]?.[name] === page[0][index]?.[name])
          && probes.some((_, p) => page[p][index]?.[name] !== resized[p][i]?.[name])));
      });
    }
  } finally {
    styles.forEach((sheet, i) => { sheet.textContent = kept[i]; });
    rendered.forEach((element, i) => { const style = inline[i]; if (style === null) element.removeAttribute("style"); else element.setAttribute("style", style); });
  }
  if (exclusionCount) excludeBaseRules(doc, styles, rendered, exclusions);
  generated.textContent = rules.join("");
  if (fallbackRules.length) fallback.textContent = fallbackRules.join("");
  else fallback.remove();
  return doc.documentElement.outerHTML;
}

const INERT_CSP = "default-src 'none'; script-src 'none'; style-src 'unsafe-inline'; img-src data:; font-src 'none'";
const ACTIVE = "script, iframe, frame, frameset, object, embed, applet, link, meta, base, portal, template, audio, video, source, track";
const FETCHING = new Set(["src", "srcset", "href", "xlink:href", "action", "formaction", "poster", "background", "data", "ping",
  "longdesc", "lowsrc", "dynsrc", "manifest", "codebase", "archive"]);

/* The snapshot as a document that can run nothing and fetch nothing: no active elements, no event
   handlers, no reference but data: and the page's own #ids, under a policy that refuses the rest. */
export function inertSource(html: string): { source: string; empty: boolean } {
  const parsed = new DOMParser().parseFromString(html, "text/html");
  for (const element of Array.from(parsed.querySelectorAll(ACTIVE))) element.remove();
  for (const element of Array.from(parsed.querySelectorAll("*"))) {
    for (const attr of Array.from(element.attributes)) {
      const name = attr.name.toLowerCase();
      if (name.startsWith("on") || (FETCHING.has(name) && !/^\s*(?:#|data:)/i.test(attr.value))) element.removeAttribute(attr.name);
    }
  }
  const policy = parsed.createElement("meta");
  policy.httpEquiv = "Content-Security-Policy";
  policy.content = INERT_CSP;
  parsed.head.prepend(policy);
  return { source: `<!doctype html>${parsed.documentElement.outerHTML}`, empty: parsed.body.childNodes.length === 0 };
}

/* Render the snapshot inert in a hidden, script-free frame of `size` and inline its computed
   presentation. If the frame can't render it, the snapshot goes as it came (the sanitiser still
   makes it safe; it just loses the variables). */
export async function computedSnapshot(html: string, size: { width: number; height: number }, scheme: ColorScheme, presentation?: SnapshotPresentation): Promise<string> {
  const { source, empty } = inertSource(html);
  const width = Math.max(320, Math.round(size.width) || 1024);
  const height = Math.max(240, Math.round(size.height) || 768);
  const frame = document.createElement("iframe");
  frame.setAttribute("sandbox", "allow-same-origin");
  frame.setAttribute("aria-hidden", "true");
  frame.tabIndex = -1;
  frame.style.cssText = `position:fixed;left:${-width - 100}px;top:0;width:${width}px;height:${height}px;border:0;visibility:hidden;pointer-events:none`;
  const loaded = new Promise<void>((resolve) => frame.addEventListener("load", () => resolve(), { once: true }));
  frame.srcdoc = source;
  document.body.append(frame);
  try {
    await loaded;
    const doc = frame.contentDocument;
    if (!doc?.body || (doc.body.childNodes.length === 0 && !empty)) return html;
    // The native page serialises the rewritten media attributes alongside their authored values.
    for (const style of doc.querySelectorAll("style[data-brindle-media]")) {
      style.setAttribute("media", style.getAttribute("data-brindle-media")!);
      style.removeAttribute("data-brindle-media");
    }
    // Far enough either side that a centred column's auto margins or a share of the width can't stay put.
    const widths = { narrow: Math.min(Math.round(0.6 * width), 640), wide: Math.max(2 * width, 2400), viewed: width };
    return inlineStyles(doc, scheme, undefined, (to) => { frame.style.width = `${widths[to]}px`; }, presentation);
  } catch {
    return html;
  } finally {
    frame.remove();
  }
}

/* Zoom, one implementation for every visual view (the session's reader and the Library's). The page
   runs in its own webview, so the zoom is the webview's: its content scales and scrolls there, never
   clipped. The reader owns the level and hands it to the frame; keys and pinch inside the page reach
   it as the page's brindle.zoom message (see the prelude in visual_scheme.rs). */
export const ZOOM_MIN = 0.5;
export const ZOOM_MAX = 3;
const ZOOM_STEP = 1.25;
export type ZoomDir = "in" | "out" | "reset";
const clampZoom = (z: number) => Math.min(ZOOM_MAX, Math.max(ZOOM_MIN, Math.round(z * 100) / 100));

/* A request to zoom: a step, or a continuous `factor` (a pinch), around a point of the page (`x`, `y`
   in its own window's pixels) so the content under the pointer stays under it. */
export type ZoomAsk = { dir: ZoomDir; factor?: number; x?: number; y?: number };
/* Where the page's scroll must move after a zoom so the point at (x, y) stays under the pointer. */
export type ZoomAnchor = { x: number; y: number; ratio: number; n: number };

export function useZoom(initial = 1) {
  const [state, setState] = useState<{ zoom: number; anchor: ZoomAnchor | null }>({ zoom: initial, anchor: null });
  const step = useCallback((ask: ZoomDir | ZoomAsk) => setState((s) => {
    const { dir, factor, x, y } = typeof ask === "string" ? { dir: ask } as ZoomAsk : ask;
    const by = factor ?? (dir === "in" ? ZOOM_STEP : 1 / ZOOM_STEP);
    const zoom = dir === "reset" ? 1 : clampZoom(s.zoom * by);
    if (zoom === s.zoom) return s;
    const anchor = x === undefined || y === undefined ? null : { x, y, ratio: s.zoom / zoom, n: (s.anchor?.n ?? 0) + 1 };
    return { zoom, anchor };
  }), []);
  return { zoom: state.zoom, anchor: state.anchor, step };
}

/* ⌘+ ⌘= ⌘− ⌘0 (Ctrl on other platforms): the direction a key event asks for, if any. */
export function zoomKey(event: Pick<KeyboardEvent, "key" | "metaKey" | "ctrlKey" | "altKey">): ZoomDir | null {
  if (!(event.metaKey || event.ctrlKey) || event.altKey) return null;
  if (event.key === "+" || event.key === "=") return "in";
  if (event.key === "-" || event.key === "_") return "out";
  if (event.key === "0") return "reset";
  return null;
}

/* Pinch and ⌘-scroll arrive as wheel events with ctrlKey (or metaKey) set. */
export function zoomWheel(event: Pick<WheelEvent, "deltaY" | "ctrlKey" | "metaKey">): ZoomAsk | null {
  if (!(event.ctrlKey || event.metaKey) || !event.deltaY) return null;
  // Proportional to the gesture, bounded so one notch of a mouse wheel is about a step.
  const factor = Math.min(ZOOM_STEP, Math.max(1 / ZOOM_STEP, Math.exp(-event.deltaY * 0.01)));
  return { dir: event.deltaY < 0 ? "in" : "out", factor };
}

export function ZoomControls({ zoom, onZoom }: { zoom: number; onZoom(dir: ZoomDir): void }) {
  const cls = "rounded px-1.5 leading-4 hover:bg-surface-2 disabled:opacity-40";
  return (
    <span className="flex items-center gap-0.5" role="group" aria-label="Zoom" data-testid="visual-zoom">
      <button type="button" className={cls} aria-label="Zoom out" disabled={zoom <= ZOOM_MIN} onClick={() => onZoom("out")}>−</button>
      <button type="button" className={cls} aria-label="Reset zoom" title="Reset zoom (⌘0)" data-testid="visual-zoom-reset" onClick={() => onZoom("reset")}>{Math.round(zoom * 100)}%</button>
      <button type="button" className={cls} aria-label="Zoom in" disabled={zoom >= ZOOM_MAX} onClick={() => onZoom("in")}>+</button>
    </span>
  );
}

export interface VisualFrameProps {
  source: VisualSource;
  title: string;
  /* The page's zoom level (1 = actual size), and the point the last change was made around. */
  zoom?: number;
  zoomAnchor?: ZoomAnchor | null;
  /* An increment asks the shell to post the current rendered outerHTML. */
  snapshotRequest?: number;
  /* A menu is open over the page: the native page steps aside (no room) so the menu shows. */
  covered?: boolean;
  /* A message the page posted, and the visual the host saw it come from. */
  onMessage(data: unknown, from: VisualSource): void;
}

/* Browser development: the frame's place. It loads nothing. */
export function PlaceholderFrame({ source, title, zoom = 1 }: VisualFrameProps) {
  return (
    <div className="flex min-h-0 flex-1 items-center justify-center p-s3 text-center text-sm text-ink-3" data-testid="visual-frame" data-src={visualSrc(source)} data-zoom={zoom} aria-label={title}>
      This visual shows here once the sandboxed view is in this build.
    </div>
  );
}

export const VisualFrame: ComponentType<VisualFrameProps> = (props) => isTauri() ? <NativeFrame {...props} /> : <PlaceholderFrame {...props} />;
