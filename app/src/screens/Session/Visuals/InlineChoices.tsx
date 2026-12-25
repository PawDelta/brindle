import { useEffect, useLayoutEffect, useRef, useState } from "react";
import type { VisualDTO } from "../../../api/client";
import { currentAppTheme } from "../../../components/useAppTheme";
import { computedSnapshot, forceScheme, inertSource, paintsOneScheme, type ColorScheme } from "./frame";

function choiceButtons(field: Element) {
  return Array.from(field.querySelectorAll<HTMLButtonElement>("button[data-option]"))
    .filter(button => button.closest("fieldset[data-choice]") === field);
}

function choiceGround(field: Element, view: Window) {
  for (let element: Element | null = field; element; element = element.parentElement) {
    const color = view.getComputedStyle(element).backgroundColor;
    if (color && color !== "transparent" && !/^(?:rgba\(.*,\s*0\)|.*\/\s*0\))$/.test(color)) return color;
  }
}

function choicePalette() {
  const theme = getComputedStyle(document.documentElement);
  return {
    appGround: theme.getPropertyValue("--canvas").trim() || "Canvas",
    appInk: theme.getPropertyValue("--ink").trim() || "CanvasText",
  };
}

// The export sanitiser keeps static elements and SVG paths. Transfer the captured classes
// from the controls and use an SVG check in place of the live mark's rotated CSS border.
function staticChoices(doc: Document) {
  const replacements = new Map<Element, Element>();
  for (const tick of doc.querySelectorAll("fieldset[data-choice] [data-choice-mark] > [data-choice-tick]")) {
    const mark = tick.parentElement!;
    tick.remove();
    if (mark.dataset.choiceMark !== "selected") continue;
    mark.style.setProperty("color", "inherit");
    const svg = doc.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 12 12");
    svg.setAttribute("style", "position:absolute;inset:0;width:100%;height:100%");
    const path = doc.createElementNS(svg.namespaceURI, "path");
    path.setAttribute("d", "M2.5 6l2.4 2.4L9.7 3.6");
    path.setAttribute("fill", "none");
    path.setAttribute("stroke", "currentColor");
    path.setAttribute("stroke-width", "1.75");
    svg.append(path);
    mark.append(svg);
  }
  for (const control of doc.querySelectorAll("fieldset[data-choice], fieldset[data-choice] legend, fieldset[data-choice] button[data-option]")) {
    const replacement = doc.createElement(control.localName === "button" ? "span" : "div");
    for (const attr of ["class", "id", "style", "aria-label"]) {
      const value = control.getAttribute(attr);
      if (value !== null) replacement.setAttribute(attr, value);
    }
    if (control.localName === "fieldset") replacement.setAttribute("role", "group");
    replacement.append(...control.childNodes);
    control.replaceWith(replacement);
    replacements.set(control, replacement);
  }
  return replacements;
}

function resetOptionAppearance(button: HTMLButtonElement) {
  const { style } = button;
  // Remove competing inline shorthands and logical properties before setting the app's styles.
  for (const property of Array.from(style)) {
    if (/^(background|border|outline|color|box-shadow)(-|$)/.test(property)) {
      style.removeProperty(property);
    }
  }
  // Use system colors until the loaded frame's page colors are available.
  style.setProperty("background-color", "Canvas", "important");
  style.setProperty("background-image", "none", "important");
  style.setProperty("background-clip", "border-box", "important");
  style.setProperty("border", "1px solid GrayText", "important");
  style.setProperty("border-image", "none", "important");
  style.setProperty("border-radius", "4px", "important");
  style.setProperty("box-shadow", "none", "important");
  style.setProperty("outline", "revert", "important"); // Keep the browser's keyboard focus indicator.
  style.setProperty("outline-offset", "revert", "important");
  style.setProperty("color", "CanvasText", "important");
  style.setProperty("transition-property", "none", "important");
}

/* No page code runs in this frame. Only the parent app attaches listeners and owns picks.
   Never accept postMessage choices from the scripted native visual for these groups. */
export function InlineChoices({ visual, html, picks, onPick, zoom, snapshotRequest, onSnapshot, onLoaded, onBack, onSend }: {
  visual: VisualDTO;
  html: string;
  picks: Record<string, string>;
  onPick(group: string, option: string): void;
  zoom: number;
  snapshotRequest: number;
  onSnapshot(html: string): void;
  /* The page is on screen. */
  onLoaded?(): void;
  onBack(): void;
  /* Enter pressed in the page: the answer bar's Send, if the answer is complete. */
  onSend(): void;
}) {
  const frame = useRef<HTMLIFrameElement>(null);
  const [frameLoaded, setFrameLoaded] = useState(false);
  const appliedScheme = useRef<{ doc: Document; scheme: ColorScheme; undo: () => void } | null>(null);
  const current = useRef({ visual, picks, onPick, zoom, onSend });
  current.current = { visual, picks, onPick, zoom, onSend };
  // The reader mounts one frame per revision. A fresh list row can update the controls
  // without replacing the document the person is reading.
  const [source] = useState(() => {
    const doc = new DOMParser().parseFromString(inertSource(html).source, "text/html");
    // Keep the frame on this CSP-protected document. Links in an inline visual are inert.
    for (const link of doc.querySelectorAll("a, area, math, math *")) {
      link.removeAttribute("href");
      link.removeAttribute("xlink:href");
    }
    for (const animation of doc.querySelectorAll("svg animate, svg set")) {
      const attribute = animation.getAttribute("attributeName");
      if (attribute === "href" || attribute?.endsWith(":href")) animation.remove();
    }
    // Reserve the state hooks for the choice controls the app inserts below.
    for (const el of doc.querySelectorAll("fieldset[data-choice] :is([data-choice-mark], [data-choice-tick], [data-choice-status], [data-choice-dot], [data-needs-answer], [data-choice-state], button[data-option][data-selected])")) {
      el.removeAttribute("data-choice-mark");
      el.removeAttribute("data-choice-tick");
      el.removeAttribute("data-choice-status");
      el.removeAttribute("data-choice-dot");
      el.removeAttribute("data-needs-answer");
      el.removeAttribute("data-choice-state");
      if (el.matches("button[data-option]")) el.removeAttribute("data-selected");
    }
    for (const group of visual.choices ?? []) {
      let field = Array.from(doc.querySelectorAll("fieldset[data-choice]")).find(el => el.getAttribute("data-choice") === group.id);
      if (!field) {
        field = doc.createElement("fieldset");
        field.setAttribute("data-choice", group.id);
        doc.body.append(field);
      }
      let heading = field.querySelector(":scope > legend") ??
        Array.from(field.querySelectorAll("h1, h2, h3, h4, h5, h6, [role='heading']"))
          .find(el => el.closest("fieldset[data-choice]") === field);
      if (!heading) {
        heading = doc.createElement("legend");
        heading.textContent = group.question;
        field.prepend(heading);
      }
      const status = doc.createElement("span");
      status.setAttribute("data-choice-status", "");
      status.style.cssText = `
        all: initial !important; display: none !important; align-items: center !important; gap: 6px !important;
        margin-inline-start: 12px !important; vertical-align: 1px !important; white-space: nowrap !important;
        font-family: inherit !important; font-size: 12px !important; font-weight: 500 !important; line-height: 1.4 !important;
      `;
      const dot = doc.createElement("span");
      dot.setAttribute("data-choice-dot", "");
      dot.setAttribute("aria-hidden", "true");
      dot.style.cssText = `
        all: initial !important; display: inline-block !important; box-sizing: border-box !important;
        flex: none !important; width: 7px !important; height: 7px !important; border-radius: 50% !important;
      `;
      status.append(dot, "Needs an answer");
      heading.append(status);
      const buttons = choiceButtons(field);
      for (const option of group.options) {
        let item = buttons.find(el => el.dataset.option === option.id);
        if (!item) {
          item = doc.createElement("button");
          item.dataset.option = option.id;
          field.append(item);
        }
        item.setAttribute("aria-label", option.label);
        const mark = doc.createElement("span");
        mark.setAttribute("data-choice-mark", "empty");
        mark.setAttribute("aria-hidden", "true");
        // Inline priority keeps page rules for button children from changing the radio mark.
        // The ring is the mark's border, coloured in refresh: WebKit expands `all` to a legacy
        // -webkit-box-shadow longhand that outranks a box-shadow set afterwards, so a shadow ring never drew.
        mark.style.cssText = `
          all: initial !important; display: inline-block !important; position: relative !important; box-sizing: border-box !important;
          width: 15px !important; height: 15px !important; flex: none !important;
          margin-inline-end: 9px !important; vertical-align: -2.5px !important; border-radius: 50% !important;
          border: 1.5px solid transparent !important;
        `;
        const tick = doc.createElement("span");
        tick.setAttribute("data-choice-tick", "");
        tick.style.cssText = `
          all: initial !important; display: block !important; position: absolute !important; box-sizing: content-box !important;
          left: 3.5px !important; top: 1px !important; width: 4px !important; height: 8px !important;
          border-style: solid !important; border-width: 0 1.75px 1.75px 0 !important;
          transform: rotate(45deg) !important;
        `;
        mark.append(tick);
        item.prepend(mark);
      }
    }
    for (const button of doc.querySelectorAll<HTMLButtonElement>("fieldset[data-choice] button[data-option]")) {
      resetOptionAppearance(button);
    }
    if (!paintsOneScheme(doc)) doc.documentElement.style.setProperty("color-scheme", currentAppTheme(), "important");
    return `<!doctype html>${doc.documentElement.outerHTML}`;
  });
  const refresh = (loaded = false) => {
    const doc = frame.current?.contentDocument;
    if (!doc?.body || !doc.defaultView) return;
    // Follow the app's light/dark scheme, not the OS's, before reading page colors.
    const scheme = currentAppTheme();
    if (loaded || appliedScheme.current?.doc !== doc || appliedScheme.current.scheme !== scheme) {
      if (appliedScheme.current?.doc === doc) appliedScheme.current.undo();
      appliedScheme.current = { doc, scheme, undo: forceScheme(doc, scheme) };
    }
    doc.documentElement.style.setProperty("zoom", String(current.current.zoom));
    paintChoices(doc, current.current, choicePalette(), loaded);
  };
  function paintChoices(doc: Document, { visual: row, picks: selected }: Pick<typeof current.current, "visual" | "picks">,
    { appGround, appInk }: ReturnType<typeof choicePalette>, loaded = false) {
    const view = doc.defaultView!;
    const closed = !!row.answer || !!row.answered_in_chat;
    for (const group of row.choices ?? []) {
      const field = Array.from(doc.querySelectorAll("fieldset[data-choice]")).find(el => el.getAttribute("data-choice") === group.id);
      if (!field) continue;
      field.setAttribute("role", "radiogroup");
      field.setAttribute("aria-label", group.question);
      const pageGround = choiceGround(field, view);
      const ground = pageGround ?? appGround;
      const ink = pageGround ? view.getComputedStyle(field).color || appInk : appInk;
      const tint = (amount: number) => `color-mix(in srgb, ${ink} ${amount}%, ${ground})`;
      const line = tint(28);
      const ring = tint(55);
      const muted = tint(78);
      const wash = tint(7);
      const legend = field.querySelector<HTMLElement>(":scope > legend");
      if (legend) {
        legend.style.setProperty("background-color", ground, "important");
        legend.style.setProperty("color", ink, "important");
      }
      const pick = selected[group.id];
      const status = Array.from(field.querySelectorAll<HTMLElement>("[data-choice-status]"))
        .find(el => el.closest("fieldset[data-choice]") === field);
      if (status) {
        const needsAnswer = !closed && !group.options.some(option => option.id === pick);
        status.parentElement?.toggleAttribute("data-needs-answer", needsAnswer);
        status.style.setProperty("display", needsAnswer ? "inline-flex" : "none", "important");
        status.style.setProperty("color", muted, "important");
        status.querySelector<HTMLElement>(":scope > [data-choice-dot]")?.style
          .setProperty("border", `1.5px solid ${muted}`, "important");
      }
      for (const item of choiceButtons(field)) {
        const id = item.dataset.option!;
        const option = group.options.find(o => o.id === id);
        item.type = "button";
        item.disabled = closed || !option;
        item.setAttribute("role", "radio");
        const checked = !!option && pick === id;
        item.setAttribute("aria-checked", String(checked));
        item.toggleAttribute("data-selected", checked);
        if (checked) item.dataset.choiceState = "soft-tint";
        else delete item.dataset.choiceState;
        item.style.setProperty("background-color", ground, "important");
        item.style.setProperty("border-color", checked ? ring : line, "important");
        item.style.setProperty("background-image", checked ? `linear-gradient(${wash}, ${wash})` : "none", "important");
        item.style.setProperty("color", item.disabled && !checked ? muted : ink, "important");
        const mark = item.querySelector<HTMLElement>(":scope > [data-choice-mark]");
        if (mark) {
          mark.dataset.choiceMark = checked ? "selected" : "empty";
          mark.style.setProperty("background-color", checked ? tint(18) : "transparent", "important");
          mark.style.setProperty("border-color", checked ? "transparent" : ring, "important");
          mark.querySelector<HTMLElement>(":scope > [data-choice-tick]")?.style
            .setProperty("border-color", checked ? ink : "transparent", "important");
        }
        // Read rendered text after loading so hidden preview text doesn't replace the label.
        if (loaded && option && !(item.innerText ?? item.textContent)?.trim()) {
          const label = doc.createElement("span");
          label.setAttribute("data-choice-label", "");
          label.style.display = "block";
          label.textContent = option.label;
          item.append(label);
        }
      }
    }
  }
  useLayoutEffect(refresh, [picks, visual, zoom]);
  useEffect(() => {
    const sync = () => refresh();
    const observer = new MutationObserver(sync);
    observer.observe(document.documentElement, { attributes: true, attributeFilter: ["data-theme", "style", "class"] });
    const light = window.matchMedia?.("(prefers-color-scheme: light)");
    const dark = window.matchMedia?.("(prefers-color-scheme: dark)");
    light?.addEventListener?.("change", sync);
    dark?.addEventListener?.("change", sync);
    return () => {
      observer.disconnect();
      light?.removeEventListener?.("change", sync);
      dark?.removeEventListener?.("change", sync);
      appliedScheme.current = null;
    };
  }, []);
  useEffect(() => {
    const element = frame.current;
    const doc = element?.contentDocument;
    if (!snapshotRequest || !frameLoaded || !element || !doc) return;
    const raw = doc.documentElement.outerHTML;
    let html = raw;
    // forceScheme also rewrites media attributes on the live stylesheets. Restore the
    // authored queries on the copy so the hidden frame can resolve the requested theme.
    if (doc.querySelector("style[media]")) {
      const parser = new DOMParser();
      const original = parser.parseFromString(source, "text/html").querySelectorAll("style[media]");
      const copy = parser.parseFromString(raw, "text/html");
      copy.querySelectorAll("style[media]").forEach((style, i) => {
        const media = original[i]?.getAttribute("media");
        if (media != null) style.setAttribute("media", media);
      });
      html = copy.documentElement.outerHTML;
    }
    const state = current.current;
    const palette = choicePalette();
    let disposed = false;
    void computedSnapshot(html, element.getBoundingClientRect(), currentAppTheme(), {
      paint: copy => paintChoices(copy, state, palette),
      replace: staticChoices,
    })
      .catch(() => raw)
      .then(snapshot => { if (!disposed) onSnapshot(snapshot); });
    return () => { disposed = true; };
  }, [snapshotRequest, frameLoaded]);
  // Older WebKit blocks even the parent's listeners with the sandboxed scripts flag
  // (WebKit bug 98951). The sanitized srcdoc's CSP forbids all document scripts.
  return <iframe ref={frame} title={visual.title} className="min-h-0 w-full flex-1 border-0"
    sandbox="allow-same-origin allow-scripts" srcDoc={source} onLoad={() => {
      const doc = frame.current?.contentDocument;
      if (!doc) return;
      // Cancel links/forms too: this document remains the inert revision we loaded.
      doc.onclick = event => {
        event.preventDefault();
        const target = event.target as Element | null;
        const option = target?.closest?.("button[data-option]");
        const group = option?.closest("fieldset[data-choice]")?.getAttribute("data-choice");
        const id = option?.getAttribute("data-option");
        const row = current.current.visual;
        if (!row.answer && !row.answered_in_chat && group && id && row.choices?.some(g => g.id === group && g.options.some(o => o.id === id))) {
          current.current.onPick(group, id);
        }
      };
      doc.onsubmit = event => event.preventDefault();
      doc.onkeydown = event => {
        if (event.defaultPrevented) return;
        if (event.key === "Enter") {
          if (event.repeat || event.isComposing || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) return;
          // A focused control keeps its own Enter (an option not picked is picked); only a picked option sends.
          const control = (event.target as Element | null)?.closest?.("button, summary, input, textarea, select, [contenteditable]");
          if (control && control.getAttribute("aria-checked") !== "true") return;
          event.preventDefault();
          current.current.onSend();
          return;
        }
        if (event.key !== "Escape") return;
        event.preventDefault();
        event.stopPropagation();
        onBack();
      };
      refresh(true);
      setFrameLoaded(true);
      onLoaded?.();
    }} />;
}
