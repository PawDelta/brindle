// The page's side of the app's theme, run inside the visual prelude (visual_scheme.rs `prelude`).
// Also loaded as it is by the vitest suite (app/src/screens/Session/Visuals/Visuals.test.tsx), so it stays plain JS.
// The host posts {type: "brindle.theme", scheme: "light" | "dark", vars} on load and whenever the app's
// theme changes. The page then follows the app, not the system: its root carries data-theme and
// color-scheme, and every prefers-color-scheme condition in its stylesheets answers the app's scheme.
() => {
  let scheme = null;
  // Each rewritten media list's own text, so a later switch starts again from what the page wrote.
  const original = new WeakMap();
  const QUERY = /\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)/gi;
  const SINGLE = /^\s*(?:(?:only\s+)?(all|screen)\s+and\s+)?\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)\s*$/i;
  const answer = (text, target = scheme) => text.split(",").map((part) => {
    if (!/prefers-color-scheme/i.test(part)) return part;
    const simple = SINGLE.exec(part);
    if (simple) return simple[2].toLowerCase() === target ? (simple[1] ? simple[1].toLowerCase() : "all") : "not all";
    const replaced = part.replace(QUERY, (_, asked) => asked.toLowerCase() === target ? "(min-width: 0px)" : "(min-width: 9999999px)");
    return !/\b(?:not|or)\b/i.test(part) && replaced.includes("(min-width: 9999999px)") ? "not all" : replaced;
  }).join(", ");
  const rewrite = (media) => {
    if (!media) return;
    const text = original.has(media) ? original.get(media) : media.mediaText;
    if (!/prefers-color-scheme/i.test(text)) return;
    original.set(media, text);
    const wanted = answer(text);
    if (media.mediaText !== wanted) media.mediaText = wanted;
  };
  // Script asks too: matchMedia("(prefers-color-scheme: …)") answers the app's scheme once the host
  // has said it, and its change listeners hear the app's switches. Other queries are the browser's.
  const system = typeof window.matchMedia === "function" ? window.matchMedia.bind(window) : null;
  const listening = new Set();
  if (system) {
    window.matchMedia = function matchMedia(query) {
      const text = String(query);
      if (!/prefers-color-scheme/i.test(text)) return system(text);
      const events = new EventTarget();
      const own = system(text);
      // The query as each app scheme answers it, as live browser lists: the rest of it (a width,
      // say) still changes them, and the one in force tells this list.
      const answered = {};
      const native = () => {
        if (!scheme) return own;
        if (!answered[scheme]) {
          const forScheme = scheme;
          answered[forScheme] = system(answer(text, forScheme));
          answered[forScheme].addEventListener?.("change", () => { if (scheme === forScheme) changed(); });
        }
        return answered[scheme];
      };
      const now = () => native().matches;
      const list = {
        media: own.media,
        get matches() { return now(); },
        onchange: null,
        addEventListener: (type, fn, options) => events.addEventListener(type, fn, options),
        removeEventListener: (type, fn, options) => events.removeEventListener(type, fn, options),
        dispatchEvent: (event) => events.dispatchEvent(event),
        addListener: (fn) => events.addEventListener("change", fn),
        removeListener: (fn) => events.removeEventListener("change", fn),
      };
      let last = now();
      const changed = () => {
        const matches = now();
        if (matches === last) return;
        last = matches;
        const event = new Event("change");
        Object.defineProperties(event, { matches: { value: matches }, media: { value: list.media } });
        if (typeof list.onchange === "function") list.onchange.call(list, event);
        events.dispatchEvent(event);
      };
      // The system's own switch still counts until the host has said the app's scheme.
      own.addEventListener?.("change", () => { if (!scheme) changed(); });
      listening.add(changed);
      return list;
    };
  }
  const visit = (rules) => {
    for (const rule of Array.from(rules)) {
      rewrite(rule.media);
      if (rule.cssRules) visit(rule.cssRules);
    }
  };
  // Whether the page paints colours of its own and has no light/dark variant of them: it was
  // written for one scheme. The app's color-scheme would only swap the browser's defaults under it
  // (canvas, text, links, controls), white text on the page's own white card, so such a page keeps
  // its scheme. Only a second palette counts as a variant: a prefers-color-scheme condition that
  // picks a picture, or that a script asks about, leaves the page's colours as they are.
  // The app's reader decides the same way (Visuals/frame.tsx `paintsOneScheme`).
  const SWITCH = /light-dark\(|\[\s*data-theme|color-scheme\s*:[^;}]*\b(?:light\b[^;}]*\bdark|dark\b[^;}]*\blight)\b/i;
  const BLOCK = /@media[^{};]*prefers-color-scheme[^{};]*\{/gi;
  const PAINTED = /(?:^|[^\w-])(?:color|background(?:-color)?)\s*:\s*([^;}]+)/gi;
  const NEUTRAL = /^(?:transparent|inherit|initial|unset|revert|revert-layer|currentcolor|none|canvas|canvastext|linktext|visitedtext|activetext|buttonface|buttontext|buttonborder|field|fieldtext|highlight|highlighttext|selecteditem|selecteditemtext|mark|marktext|graytext|accentcolor|accentcolortext)$/i;
  // A declaration that can carry a colour: its property, then its value.
  const COLOURED = /(?:^|[^\w-])(color|background(?:-color|-image)?|border(?:-(?:top|right|bottom|left|block|inline)(?:-start|-end)?)?(?:-color)?|outline(?:-color)?|box-shadow|text-shadow|fill|stroke|caret-color|accent-color|text-decoration(?:-color)?|column-rule(?:-color)?|stop-color|flood-color)\s*:\s*([^;}]+)/gi;
  const DEFINED = /(?:^|[^\w-])(--[\w-]+)\s*:\s*([^;}]+)/g;
  const NAMED_COLOUR = "aliceblue|antiquewhite|aqua|aquamarine|azure|beige|bisque|black|blanchedalmond|blue|blueviolet|brown|burlywood|cadetblue|chartreuse|chocolate|coral|cornflowerblue|cornsilk|crimson|cyan|darkblue|darkcyan|darkgoldenrod|darkgray|darkgreen|darkgrey|darkkhaki|darkmagenta|darkolivegreen|darkorange|darkorchid|darkred|darksalmon|darkseagreen|darkslateblue|darkslategray|darkslategrey|darkturquoise|darkviolet|deeppink|deepskyblue|dimgray|dimgrey|dodgerblue|firebrick|floralwhite|forestgreen|fuchsia|gainsboro|ghostwhite|gold|goldenrod|gray|green|greenyellow|grey|honeydew|hotpink|indianred|indigo|ivory|khaki|lavender|lavenderblush|lawngreen|lemonchiffon|lightblue|lightcoral|lightcyan|lightgoldenrodyellow|lightgray|lightgreen|lightgrey|lightpink|lightsalmon|lightseagreen|lightskyblue|lightslategray|lightslategrey|lightsteelblue|lightyellow|lime|limegreen|linen|magenta|maroon|mediumaquamarine|mediumblue|mediumorchid|mediumpurple|mediumseagreen|mediumslateblue|mediumspringgreen|mediumturquoise|mediumvioletred|midnightblue|mintcream|mistyrose|moccasin|navajowhite|navy|oldlace|olive|olivedrab|orange|orangered|orchid|palegoldenrod|palegreen|paleturquoise|palevioletred|papayawhip|peachpuff|peru|pink|plum|powderblue|purple|rebeccapurple|red|rosybrown|royalblue|saddlebrown|salmon|sandybrown|seagreen|seashell|sienna|silver|skyblue|slateblue|slategray|slategrey|snow|springgreen|steelblue|tan|teal|thistle|tomato|turquoise|violet|wheat|white|whitesmoke|yellow|yellowgreen";
  const SYSTEM_COLOUR = "canvas|canvastext|linktext|visitedtext|activetext|buttonface|buttontext|buttonborder|field|fieldtext|highlight|highlighttext|selecteditem|selecteditemtext|mark|marktext|graytext|accentcolor|accentcolortext";
  // A colour written out: hex, a colour function, a named colour or one of the browser's. Not
  // currentColor or transparent, nor a width, a line style or a position.
  const COLOUR = new RegExp(`#[0-9a-f]{3,8}(?![\\w-])|(?<![\\w-])(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix)\\(|(?<![\\w-])(?:${NAMED_COLOUR}|${SYSTEM_COLOUR})(?![\\w(-])`, "i");
  // Each colour of a value: one written out (a function with its arguments), or a custom property read.
  const COLOURS = new RegExp(`#[0-9a-f]{3,8}(?![\\w-])|(?<![\\w-])(?:rgba?|hsla?|hwb|lab|lch|oklab|oklch|color|color-mix|var)\\([^()]*(?:\\([^()]*\\)[^()]*)*\\)|(?<![\\w-])(?:${NAMED_COLOUR}|${SYSTEM_COLOUR})(?![\\w(-])`, "gi");
  // An innermost rule: its selector, then its declarations.
  const RULE = /([^{};]+)\{([^{}]*)\}/g;
  // Values that take a text or ground colour away, back to what is behind it or the browser's own.
  const CLEARED = /^(?:transparent|none|inherit|initial|unset|revert|revert-layer|currentcolor)$/i;
  const TEXT_OR_GROUND = /^(?:color|background(?:-color)?)$/i;
  const referenced = (value) => Array.from(value.matchAll(/var\(\s*(--[\w-]+)/g), (use) => use[1]);
  // Whether the page fixes a text or ground colour of its own, which the browser's defaults must go with.
  const paints = (css) => Array.from(css.matchAll(PAINTED)).some((declared) => !NEUTRAL.test(declared[1].replace(/!\s*important/i, "").trim()));
  // A value that is only widths and line styles: no colour, nor a colour's parts (bare numbers).
  const GEOMETRY = /^(?:\s*(?:[+-]?(?:\d+\.?\d*|\.\d+)(?:px|r?em|ex|ch|vw|vh|vmin|vmax|pt|pc|cm|mm|in|q)|thin|medium|thick|solid|dashed|dotted|double|groove|ridge|inset|outset)\s*)+$/i;
  // The shorthand a colour-bearing property belongs to: border-color and border-top answer for border.
  const FAMILY = /^(?:background|border|outline|text-decoration|column-rule)/i;
  const bare = (value) => value.replace(/url\([^)]*\)/gi, "").replace(/(["'])(?:\\.|(?!\1).)*\1/g, "");
  // Whether a value names a colour, or reads a custom property that may hold one, whole or in parts
  // (rgb(var(--surface))). A picture's address and quoted text name none, nor does a custom
  // property that only ever holds widths (`geometry`).
  const namesColour = (value, geometry) => referenced(bare(value)).some((name) => !geometry.has(name)) || COLOUR.test(bare(value));
  // The colours of a value, apart from its widths, line styles and positions.
  const palette = (value) => (bare(value).match(COLOURS) || []).map((colour) => colour.replace(/\s+/g, "").toLowerCase()).join(" ");
  const ruleKey = (selector, property) => `${selector.trim().replace(/\s+/g, " ")}|${((FAMILY.exec(property) || [property])[0]).toLowerCase()}`;
  // The custom properties that only ever hold widths and line styles.
  const geometryProperties = (css) => {
    const only = new Map();
    for (const definition of css.matchAll(DEFINED)) {
      only.set(definition[1], (only.has(definition[1]) ? only.get(definition[1]) : true) && GEOMETRY.test(definition[2].replace(/!\s*important/i, "")));
    }
    return new Set(Array.from(only).filter(([, widths]) => widths).map(([name]) => name));
  };
  // A sheet's plain rules that stand under no at-rule and hold no nested rule, and the rest of it.
  const byDepth = (css) => {
    let top = "";
    let nested = "";
    let from = 0;
    let depth = 0;
    for (let at = 0; at < css.length; at++) {
      if (css[at] === "{") depth++;
      else if (css[at] === "}" && depth && !--depth) {
        const block = css.slice(from, at + 1);
        if (block.indexOf("{") === block.lastIndexOf("{") && !/^[\s;]*@/.test(block)) top += block;
        else nested += block;
        from = at + 1;
      }
    }
    return { top, nested };
  };
  // What the page's unconditional rules give each selector's colour-bearing property (by its
  // shorthand): the palette, or null where it is not settled. Rules of one selector that disagree
  // settle nothing, nor does a rule under another condition (@media (min-width), @supports, a
  // nested rule): it may not apply where the scheme condition does.
  const settledColours = (css) => {
    const settled = new Map();
    const { top, nested } = byDepth(css);
    for (const rule of top.matchAll(RULE)) {
      for (const declared of rule[2].matchAll(COLOURED)) {
        const key = ruleKey(rule[1], declared[1]);
        const colours = palette(declared[2]);
        settled.set(key, settled.has(key) && settled.get(key) !== colours ? null : colours);
      }
    }
    for (const rule of nested.matchAll(RULE)) {
      for (const declared of rule[2].matchAll(COLOURED)) settled.set(ruleKey(rule[1], declared[1]), null);
    }
    return settled;
  };
  // The custom properties a colour reads, directly or through another custom property.
  const colourProperties = (css) => {
    const read = new Set(Array.from(css.matchAll(COLOURED)).flatMap((declared) => referenced(declared[2])));
    const defined = Array.from(css.matchAll(DEFINED), (definition) => [definition[1], referenced(definition[2])]);
    for (let grew = true; grew;) {
      grew = false;
      for (const [name, inner] of defined) {
        if (!read.has(name)) continue;
        for (const other of inner) if (!read.has(other)) { read.add(other); grew = true; }
      }
    }
    return read;
  };
  // Rules under a scheme condition may change the palette when a declaration there names a colour
  // (the browser's Canvas too) or reads a custom property, or clears the text or ground colour, or
  // a custom property a colour reads is given another value, whatever it is (a whole colour, its
  // parts, transparent). A new border width does not, around currentColor or the colour the same
  // selector already has unconditionally, or through a custom property that only holds widths; nor
  // another picture, nor new spacing. When in doubt this says yes (an !important declaration can
  // beat rules it is not compared with): the page then gets the app's color-scheme, as every page
  // did before this check.
  const repaints = (css, read, geometry, settled) => {
    const changes = (property, written, selector) => {
      const value = written.replace(/!\s*important/i, "").trim();
      if (TEXT_OR_GROUND.test(property) && CLEARED.test(value)) return true;
      if (!namesColour(value, geometry)) return false;
      return selector === null || value !== written.trim() || settled.get(ruleKey(selector, property)) !== palette(value);
    };
    return Array.from(css.matchAll(RULE)).some((rule) => Array.from(rule[2].matchAll(COLOURED)).some((declared) => changes(declared[1], declared[2], rule[1])))
      // A declaration outside a plain rule (nested CSS) has no selector to compare by.
      || Array.from(css.replace(RULE, "").matchAll(COLOURED)).some((declared) => changes(declared[1], declared[2], null))
      || Array.from(css.matchAll(DEFINED)).some((definition) => read.has(definition[1]) && !geometry.has(definition[1]));
  };
  // A sheet's text split by scheme: the rules inside each @media block that asks for one, and the rest.
  const byScheme = (css) => {
    const conditional = [];
    let rest = "";
    let from = 0;
    for (const rule of css.matchAll(BLOCK)) {
      if (rule.index < from) continue;
      const start = rule.index + rule[0].length;
      let end = start;
      for (let depth = 1; end < css.length && depth; end++) depth += css[end] === "{" ? 1 : css[end] === "}" ? -1 : 0;
      conditional.push(css.slice(start, end));
      rest += css.slice(from, rule.index);
      from = end;
    }
    return { conditional, rest: rest + css.slice(from) };
  };
  const oneScheme = () => {
    // A sheet's text stays as the page wrote it; a media attribute this script rewrote is read from its copy.
    const sheets = Array.from(document.querySelectorAll("style"), (style) => ({
      media: style.getAttribute("data-brindle-media") || style.getAttribute("media") || "",
      css: (style.textContent || "").replace(/\/\*[\s\S]*?\*\//g, ""),
    }));
    const css = [
      ...sheets.map((sheet) => sheet.css),
      ...Array.from(document.querySelectorAll("[style]"), (element) => element.getAttribute("style") || ""),
      ...Array.from(document.querySelectorAll('meta[name="color-scheme" i]'), (meta) => `color-scheme:${meta.getAttribute("content") || ""}`),
    ].join(";");
    const asksScheme = (sheet) => /prefers-color-scheme/i.test(sheet.media);
    // A sheet under another media condition reads as an @media block of that condition.
    const split = byScheme(sheets.filter((sheet) => !asksScheme(sheet))
      .map((sheet) => (sheet.media.trim() ? `@media ${sheet.media}{${sheet.css}}` : sheet.css)).join(";"));
    const conditional = [...split.conditional, ...sheets.filter(asksScheme).map((sheet) => sheet.css)];
    const read = colourProperties(css);
    const geometry = geometryProperties(css);
    const settled = settledColours(split.rest);
    if (SWITCH.test(css) || conditional.some((rules) => repaints(rules, read, geometry, settled))) return false;
    return paints(css);
  };
  // While this script's color-scheme stands on the root: what it set, and the page's own inline
  // declaration it stands in for, put back when the page turns out one-scheme.
  let held = null;
  const applyScheme = (root) => {
    const style = root.style;
    const value = style.getPropertyValue("color-scheme");
    const priority = style.getPropertyPriority("color-scheme");
    // The page wrote its own since: that one is the page's now, and nothing of this script's is left.
    if (held && (value !== held.set || priority !== "important")) held = null;
    if (oneScheme()) {
      if (held) {
        if (held.value) style.setProperty("color-scheme", held.value, held.priority);
        else style.removeProperty("color-scheme");
      }
      held = null;
    } else if (!held || held.set !== scheme) {
      const own = held || { value, priority };
      style.setProperty("color-scheme", scheme, "important");
      held = { set: scheme, value: own.value, priority: own.priority };
    }
  };
  const apply = () => {
    if (!scheme) return;
    const root = document.documentElement;
    if (root) {
      if (root.getAttribute("data-theme") !== scheme) root.setAttribute("data-theme", scheme);
      applyScheme(root);
    }
    for (const sheet of Array.from(document.styleSheets)) {
      rewrite(sheet.media);
      try { visit(sheet.cssRules); } catch (_) { /* a sheet the page can't read has nothing to rewrite */ }
    }
    // <picture> sources and the like choose by media too.
    for (const source of Array.from(document.querySelectorAll("source[media], link[media], style[media]"))) {
      const text = source.getAttribute("data-brindle-media") ?? source.getAttribute("media");
      if (!/prefers-color-scheme/i.test(text)) continue;
      source.setAttribute("data-brindle-media", text);
      const wanted = answer(text);
      if (source.getAttribute("media") !== wanted) source.setAttribute("media", wanted);
    }
  };
  // Stylesheets the page adds later (or a script resetting the root) are brought in line as well.
  let queued = false;
  const later = () => {
    if (queued || !scheme) return;
    queued = true;
    Promise.resolve().then(() => { queued = false; apply(); });
  };
  new MutationObserver(later).observe(document, { subtree: true, childList: true, attributes: true, attributeFilter: ["data-theme", "style", "media"] });
  document.addEventListener("load", later, true);
  window.addEventListener("message", (event) => {
    const m = event.data;
    if (event.origin !== "brindle://host" || !m || m.type !== "brindle.theme") return;
    if (m.scheme !== "light" && m.scheme !== "dark") return;
    scheme = m.scheme;
    apply();
    for (const changed of listening) changed();
  });
}
