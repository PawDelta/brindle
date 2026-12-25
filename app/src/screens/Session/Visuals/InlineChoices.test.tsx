import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import type { VisualDTO } from "../../../api/client";
import { forceScheme } from "./frame";
import { InlineChoices } from "./InlineChoices";
import { VisualReader } from "./VisualReader";

afterEach(() => {
  cleanup();
  delete document.documentElement.dataset.theme;
  vi.unstubAllGlobals();
});

const pageHtml = `
    <style>
      body { background: #18181a; color: #ececee; }
      #recommendation {
        border: 2px solid purple !important;
        background: lavender linear-gradient(lavender, purple) !important;
        border-radius: 99px !important;
        box-shadow: 0 0 0 4px purple !important;
        outline: 4px solid purple !important;
        color: purple !important;
      }
      fieldset button [data-choice-mark] { display: none !important; }
      #recommendation small { color: purple; }
    </style>
    <fieldset data-choice="first">
      <legend>First question</legend>
      <button id="recommendation" data-option="A" data-selected data-choice-state="soft-tint" style="border-width: 3px !important">Option A <small>my pick</small></button>
      <button data-option="B">Option B</button>
    </fieldset>
    <fieldset data-choice="second">
      <legend>Second question</legend>
      <button data-option="C">Option C</button>
    </fieldset>`;

const visual: VisualDTO = {
  id: "v_inline", session: "supervisor", by: "supervisor", kind: "visual", rev: 1,
  title: "Two choices", answer: null, kept: false, unread: false, created_at: 0,
  choices: [
    { id: "first", question: "First question", options: [{ id: "A", label: "Option A" }, { id: "B", label: "Option B" }] },
    { id: "second", question: "Second question", options: [{ id: "C", label: "Option C" }] },
  ],
};

async function openChoices(html = pageHtml, theme = "--canvas: #fff; --ink: #263831;", answerVisual = vi.fn()) {
  const client = {
    visuals: vi.fn(), answerVisual, dismissVisual: vi.fn(),
    keepVisual: vi.fn(), unkeepVisual: vi.fn(), markVisualRead: vi.fn(),
    visualPage: async () => html,
  };
  render(<>
    <style>{`:root { ${theme} }`}</style>
    <VisualReader client={client} visual={visual} onBack={() => {}} onAnswered={() => {}} />
  </>);
  const frame = await screen.findByTitle<HTMLIFrameElement>(visual.title);
  const doc = frame.contentDocument!;
  // jsdom does not load srcdoc into the frame.
  doc.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
  fireEvent.load(frame);
  return doc;
}

it.each([
  {
    surface: "a light page card",
    html: `
      <style>
        body { background: #333; }
        article { background: #fff; color: #232323; }
      </style>
      <article>
        <div>
          <fieldset data-choice="first">
            <button data-option="A">Option A</button>
          </fieldset>
        </div>
      </article>`,
    background: "rgb(255, 255, 255)",
    ink: "rgb(35, 35, 35)",
    // Written for one scheme: the browser's dark defaults would put white text on its white card.
    scheme: "",
  },
  {
    // A scheme condition that only swaps a picture is no second palette: the card stays white.
    surface: "a light page card that swaps its picture in dark",
    html: `
      <style>
        article { background: #fff; color: #232323; }
        @media (prefers-color-scheme: dark) { .lit { display: none; } }
      </style>
      <article>
        <i class="lit"></i>
        <fieldset data-choice="first">
          <button data-option="A">Option A</button>
        </fieldset>
      </article>`,
    background: "rgb(255, 255, 255)",
    ink: "rgb(35, 35, 35)",
    scheme: "",
  },
  {
    surface: "an unstyled page",
    html: '<fieldset data-choice="first"><button data-option="A">Option A</button></fieldset>',
    background: "rgb(24, 24, 26)",
    ink: "rgb(244, 244, 245)",
    scheme: "dark",
  },
])("uses a matching ground and ink on $surface in a dark app", async ({ html, background, ink, scheme }) => {
  document.documentElement.dataset.theme = "dark";
  const doc = await openChoices(html, "--canvas: #18181a; --ink: #f4f4f5;");
  const option = doc.querySelector('[data-option="A"]')!;
  const style = doc.defaultView!.getComputedStyle(option);
  expect(style.backgroundColor).toBe(background);
  expect(style.color).toBe(ink);
  expect(doc.documentElement.style.getPropertyValue("color-scheme")).toBe(scheme);
});

it("marks only the user's pick when the page highlights a different option", async () => {
  const doc = await openChoices();
  const recommended = doc.querySelector<HTMLButtonElement>('[data-option="A"]')!;
  const picked = doc.querySelector<HTMLButtonElement>('[data-option="B"]')!;
  const neutral = doc.querySelector<HTMLButtonElement>('[data-option="C"]')!;
  expect(doc.querySelector("[data-choice-state]")).toBeNull();
  const chrome = (button: HTMLButtonElement) => {
    const style = doc.defaultView!.getComputedStyle(button);
    return {
      border: [style.borderTopWidth, style.borderTopStyle, style.borderTopColor],
      background: style.backgroundColor,
      backgroundImage: style.backgroundImage,
      borderRadius: style.borderRadius,
      boxShadow: style.boxShadow,
      outline: style.outline,
      color: style.color,
    };
  };

  fireEvent.click(recommended);
  const selectedChrome = chrome(recommended);
  fireEvent.click(picked);

  expect(Array.from(doc.querySelectorAll("button[data-selected]"))).toEqual([picked]);
  expect(Array.from(doc.querySelectorAll('[data-choice-state="soft-tint"]'))).toEqual([picked]);
  expect(chrome(recommended)).toEqual(chrome(neutral));
  expect(chrome(neutral).background).not.toBe("rgba(0, 0, 0, 0)");
  expect(chrome(picked)).toEqual(selectedChrome);
  expect(selectedChrome.border).not.toEqual(chrome(neutral).border);
  expect(selectedChrome.background).toBe(chrome(neutral).background);
  expect(selectedChrome.backgroundImage).not.toBe(chrome(neutral).backgroundImage);
  const note = recommended.querySelector("small")!;
  expect(doc.defaultView!.getComputedStyle(note).color).not.toBe(chrome(recommended).color);
  const filled = picked.querySelector('[data-choice-mark="selected"]')!;
  const empty = recommended.querySelector('[data-choice-mark="empty"]')!;
  expect(doc.defaultView!.getComputedStyle(filled).display).toBe("inline-block");
  expect(doc.defaultView!.getComputedStyle(empty).display).toBe("inline-block");
  // The unpicked circle is outlined by its border: WebKit drops a box-shadow set after `all: initial`.
  const ring = (mark: Element) => {
    const style = doc.defaultView!.getComputedStyle(mark);
    return [style.borderTopStyle, style.borderTopColor];
  };
  expect(ring(empty)[0]).toBe("solid");
  expect(ring(empty)[1]).not.toBe(ring(filled)[1]);
});

it("sends the picks on Enter pressed inside the page, once every question has one", async () => {
  const answer = vi.fn(async () => visual);
  const doc = await openChoices(undefined, undefined, answer);
  const option = (id: string) => doc.querySelector<HTMLElement>(`[data-option="${id}"]`)!;
  const enter = (target: Element, init = {}) => act(async () => { fireEvent.keyDown(target, { key: "Enter", ...init }); });
  fireEvent.click(option("A"));
  await enter(doc.body);          // the second question has no pick yet
  fireEvent.click(option("C"));
  await enter(option("B"));       // an option not picked: Enter picks it, natively
  await enter(doc.body, { shiftKey: true });
  await enter(doc.body, { isComposing: true });
  expect(answer).not.toHaveBeenCalled();
  await enter(option("C"));       // where the click left the focus
  expect(answer).toHaveBeenCalledOnce();
  expect(answer).toHaveBeenCalledWith(visual.id, visual.rev, undefined, "", undefined, { first: "A", second: "C" });
});

it("clears each legend's needs-answer state as the remaining count drops", async () => {
  const doc = await openChoices();
  const first = doc.querySelector('[data-choice="first"] legend')!;
  const second = doc.querySelector('[data-choice="second"] legend')!;
  const status = first.querySelector("[data-choice-status]")!;
  const send = screen.getByTestId<HTMLButtonElement>("visual-send");

  expect(first.hasAttribute("data-needs-answer")).toBe(true);
  expect(doc.defaultView!.getComputedStyle(status).display).toBe("inline-flex");
  expect(second.hasAttribute("data-needs-answer")).toBe(true);
  expect(screen.getByTestId("visual-unpicked").dataset.remaining).toBe("2");
  expect(send.disabled).toBe(true);

  fireEvent.click(doc.querySelector('[data-option="B"]')!);

  expect(first.hasAttribute("data-needs-answer")).toBe(false);
  expect(doc.defaultView!.getComputedStyle(status).display).toBe("none");
  expect(second.hasAttribute("data-needs-answer")).toBe(true);
  expect(screen.getByTestId("visual-unpicked").dataset.remaining).toBe("1");
  expect(send.disabled).toBe(true);

  fireEvent.click(doc.querySelector('[data-option="C"]')!);

  expect(second.hasAttribute("data-needs-answer")).toBe(false);
  expect(screen.queryByTestId("visual-unpicked")).toBeNull();
  expect(send.disabled).toBe(false);
});

type Scheme = "light" | "dark";

const APP_TOKENS: Record<Scheme, string> = {
  light: "--canvas: #f4f6f6; --ink: #0e1716;",
  dark: "--canvas: #080d0b; --ink: #e8f0eb;",
};

const themedPageHtml = `
  <style>
    :root { --bg: #fbfbfa; --panel: #ffffff; --ink: #1d1d1f; --line: #e7e7e4; }
    @media (prefers-color-scheme: dark) {
      :root { --bg: #18181a; --panel: #202023; --ink: #ececee; --line: #2e2e32; }
    }
    body { margin: 0; background: var(--bg); color: var(--ink); }
    fieldset { background: var(--panel); border: 1px solid var(--line); }
    button { background: var(--bg); color: var(--ink); border: 1px solid var(--line); }
  </style>
  <fieldset data-choice="first">
    <legend>First question</legend>
    <button data-option="A">Option A</button>
    <button data-option="B">Option B</button>
  </fieldset>
`;

/* Minimal browser-faithful CSS cascade for jsdom, which neither evaluates prefers-color-scheme
   @media rules nor resolves var() inside getComputedStyle. Evaluates prefers-color-scheme against
   the simulated OS `system` scheme unless the page rewrote the media query. */
function installBrowserStyles(doc: Document, system: () => Scheme, width = 800) {
  const view = doc.defaultView!;
  const realComputed = view.getComputedStyle.bind(view);
  const matchesMedia = (text: string): boolean => {
    const trimmed = text.trim();
    if (!trimmed) return true;
    return trimmed.split(",").some((raw) => {
      const part = raw.trim().toLowerCase();
      if (!part || part === "all" || part === "screen") return true;
      if (part === "not all") return false;
      const negated = part.startsWith("not ");
      const body = negated ? part.slice(4) : part;
      const schemeOk = Array.from(body.matchAll(/\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)/g))
        .every((m) => m[1] === system());
      const minOk = Array.from(body.matchAll(/\(\s*min-width\s*:\s*(-?\d+)px\s*\)/g))
        .every((m) => width >= Number(m[1]));
      const maxOk = Array.from(body.matchAll(/\(\s*max-width\s*:\s*(-?\d+)px\s*\)/g))
        .every((m) => width <= Number(m[1]));
      const matched = schemeOk && minOk && maxOk;
      return negated ? !matched : matched;
    });
  };
  const collectRules = (rules: CSSRuleList, out: CSSStyleRule[]) => {
    for (const rule of Array.from(rules)) {
      if ("media" in rule && "cssRules" in rule) {
        if (matchesMedia((rule as CSSMediaRule).media.mediaText)) collectRules((rule as CSSMediaRule).cssRules, out);
      } else if ("selectorText" in rule && "style" in rule) {
        out.push(rule as CSSStyleRule);
      }
    }
  };
  const activeRules = (): CSSStyleRule[] => {
    const out: CSSStyleRule[] = [];
    for (const style of doc.querySelectorAll("style")) {
      if (!style.sheet || !matchesMedia(style.media)) continue;
      try { collectRules(style.sheet.cssRules, out); } catch { /* ignore */ }
    }
    return out;
  };
  const readColorScheme = (rules: CSSStyleRule[]): string => {
    const root = doc.documentElement;
    let normal = "";
    let important = "";
    const check = (style: CSSStyleDeclaration | undefined) => {
      if (!style) return;
      const value = style.getPropertyValue("color-scheme").trim();
      if (!value) return;
      if (style.getPropertyPriority("color-scheme") === "important") important = value;
      else normal = value;
    };
    for (const rule of rules) if (root.matches(rule.selectorText)) check(rule.style);
    check(root.style);
    return important || normal || "normal";
  };
  const toRgb = (raw: string, scheme: string): string => {
    const value = raw.trim();
    const hex3 = /^#([0-9a-f])([0-9a-f])([0-9a-f])$/i.exec(value);
    if (hex3) return `rgb(${parseInt(hex3[1] + hex3[1], 16)}, ${parseInt(hex3[2] + hex3[2], 16)}, ${parseInt(hex3[3] + hex3[3], 16)})`;
    const hex6 = /^#([0-9a-f]{2})([0-9a-f]{2})([0-9a-f]{2})$/i.exec(value);
    if (hex6) return `rgb(${parseInt(hex6[1], 16)}, ${parseInt(hex6[2], 16)}, ${parseInt(hex6[3], 16)})`;
    const dark = /\bdark\b/i.test(scheme) && !/\blight\b/i.test(scheme);
    if (/^canvas$/i.test(value)) return dark ? "rgb(18, 18, 18)" : "rgb(255, 255, 255)";
    if (/^canvastext$/i.test(value)) return dark ? "rgb(255, 255, 255)" : "rgb(0, 0, 0)";
    return value;
  };
  const varsFor = (element: Element, rules: CSSStyleRule[]): Record<string, string> => {
    const chain: Element[] = [];
    for (let el: Element | null = element; el; el = el.parentElement) chain.unshift(el);
    const vars: Record<string, string> = {};
    for (const el of chain) {
      for (const rule of rules) {
        if (!el.matches(rule.selectorText)) continue;
        for (let i = 0; i < rule.style.length; i++) {
          const name = rule.style.item(i);
          if (name.startsWith("--")) vars[name] = rule.style.getPropertyValue(name).trim();
        }
      }
      const inline = (el as HTMLElement).style;
      if (inline) {
        for (let i = 0; i < inline.length; i++) {
          const name = inline.item(i);
          if (name.startsWith("--")) vars[name] = inline.getPropertyValue(name).trim();
        }
      }
    }
    return vars;
  };
  const resolveVars = (value: string, vars: Record<string, string>): string =>
    value.replace(/var\(\s*(--[\w-]+)\s*(?:,\s*([^)]+))?\)/g, (_, name: string, fallback?: string) =>
      vars[name] ? resolveVars(vars[name], vars) : (fallback?.trim() ?? ""));
  const readColorProp = (element: Element, prop: "background-color" | "color", rules: CSSStyleRule[], scheme: string): string => {
    const vars = varsFor(element, rules);
    let normal = "";
    let important = "";
    const check = (style: CSSStyleDeclaration | undefined) => {
      if (!style) return;
      const direct = style.getPropertyValue(prop).trim();
      const short = prop === "background-color" ? style.getPropertyValue("background").trim() : "";
      const raw = direct || short;
      if (!raw) return;
      const prio = direct ? style.getPropertyPriority(prop) : style.getPropertyPriority("background");
      const resolved = resolveVars(raw, vars).trim();
      if (!resolved) return;
      if (prio === "important") important = resolved;
      else normal = resolved;
    };
    for (const rule of rules) if (element.matches(rule.selectorText)) check(rule.style);
    check((element as HTMLElement).style);
    const winner = important || normal;
    if (winner) return toRgb(winner, scheme);
    if (prop === "color") {
      return element.parentElement ? readColorProp(element.parentElement, "color", rules, scheme) : toRgb("CanvasText", scheme);
    }
    return "rgba(0, 0, 0, 0)";
  };
  view.getComputedStyle = ((element: Element, pseudo?: string | null) => {
    // jsdom has no pseudo-element computed styles.
    if (pseudo) return doc.createElement("span").style;
    const base = realComputed(element);
    const rules = activeRules();
    const colorScheme = readColorScheme(rules);
    const bg = readColorProp(element, "background-color", rules, colorScheme);
    const ink = readColorProp(element, "color", rules, colorScheme);
    return new Proxy(base, {
      get(target, prop, receiver) {
        if (prop === "backgroundColor") return bg;
        if (prop === "color") return ink;
        if (prop === "colorScheme") return colorScheme;
        if (prop === "getPropertyValue") {
          return (name: string) => name === "background-color" ? bg : name === "color" ? ink : name === "color-scheme" ? colorScheme : target.getPropertyValue(name);
        }
        const value = Reflect.get(target, prop, receiver);
        return typeof value === "function" ? value.bind(target) : value;
      },
    });
  }) as typeof view.getComputedStyle;
}

function stubSystemScheme(system: () => Scheme) {
  vi.stubGlobal("matchMedia", (query: string) => ({
    media: query,
    get matches() {
      const m = /\(\s*prefers-color-scheme\s*:\s*(light|dark)\s*\)/i.exec(query);
      return m ? m[1].toLowerCase() === system() : false;
    },
    addEventListener() {},
    removeEventListener() {},
  }));
}

it.each([
  { app: "dark", system: "light", body: "24, 24, 26", panel: "32, 32, 35", small: "46, 46, 50", width: "360px" },
  { app: "light", system: "dark", body: "251, 251, 250", panel: "255, 255, 255", small: "29, 29, 31", width: "420px" },
] as const)("exports literal colours with app $app and system $system", async ({ app, system, body, panel, small, width }) => {
  const row = {
    ...visual,
    choices: [visual.choices![0]],
  };
  const html = themedPageHtml.replace("Option A", "Option A <small>my pick</small>")
    + '<style>fieldset { margin-top: 14px; } button { padding: 12px 16px; width: 240px; height: 48px; }</style>'
    + '<style media="(prefers-color-scheme: dark)">small { color: var(--line); } body { width: 360px; }</style>'
    + '<style>@media (prefers-color-scheme: light) { body { width: 420px; } }</style>'
    + '<script>document.body.remove()</script>';
  document.documentElement.dataset.theme = app;
  stubSystemScheme(() => system);
  const snapshots: string[] = [];
  const picks = { first: "B" };
  const page = (snapshotRequest: number) => (
    <InlineChoices visual={row} html={html} picks={picks} zoom={1} onPick={() => {}} onSend={() => {}} onBack={() => {}}
      snapshotRequest={snapshotRequest} onSnapshot={html => snapshots.push(html)} />
  );
  const load = (frame: HTMLIFrameElement) => {
    const doc = frame.contentDocument!;
    const parsed = new DOMParser().parseFromString(frame.srcdoc, "text/html");
    doc.documentElement.innerHTML = parsed.documentElement.innerHTML;
    for (const attr of parsed.documentElement.attributes) doc.documentElement.setAttribute(attr.name, attr.value);
    installBrowserStyles(doc, () => system);
    fireEvent.load(frame);
    return doc;
  };
  const { rerender } = render(page(0));
  const visible = screen.getByTitle<HTMLIFrameElement>(row.title);
  await act(async () => { load(visible); });
  const live = visible.contentDocument!;
  const beforeRequest = live.documentElement.outerHTML;

  rerender(page(1));
  expect(live.documentElement.outerHTML).toBe(beforeRequest);
  const hidden = document.querySelector<HTMLIFrameElement>('iframe[aria-hidden="true"]');
  if (hidden) await act(async () => {
    // A theme change after the request must not recolour the copy being rendered.
    document.documentElement.dataset.theme = system;
    load(hidden);
    await Promise.resolve();
    document.documentElement.dataset.theme = app;
  });

  expect(snapshots).toHaveLength(1);
  const result = new DOMParser().parseFromString(snapshots[0], "text/html");
  const css = result.head.lastElementChild!.textContent!;
  const rule = (selector: string, prefix = "brindle-s") => {
    return Array.from(result.querySelector(selector)!.classList)
      .filter(name => name.startsWith(prefix))
      .map(name => new RegExp(`\\.${name}\\{([^}]*)\\}`).exec(css)?.[1] ?? "")
      .join(";");
  };
  expect(rule("body")).toContain(`background-color:rgb(${body})`);
  expect(snapshots[0]).not.toContain("prefers-color-scheme");
  const sheets = Array.from(result.querySelectorAll("style"), style => style.textContent).join("");
  expect(sheets).toMatch(new RegExp(`width:\\s*${width}`));
  expect(sheets).not.toContain(app === "dark" ? "420px" : "360px");
  const group = result.querySelector('div[role="group"]');
  const picked = 'span[aria-label="Option B"]';
  expect(group?.querySelector(`${picked} svg path`)).toBeTruthy();
  expect(group?.querySelector(picked)?.textContent).toBe(row.choices[0].options[1].label);
  expect(group?.querySelector('span[aria-label="Option A"] svg')).toBeNull();
  expect(result.querySelector("fieldset, legend, button, [data-choice], [data-option]")).toBeNull();
  expect(rule(picked)).toContain(`background-color:rgb(${panel})`);
  expect(rule('div[role="group"]', "brindle-z")).toContain("margin-top:14px !important");
  const pickedSize = rule(picked, "brindle-z");
  expect(pickedSize).toContain("padding-top:12px !important");
  expect(pickedSize).toContain("padding-left:16px !important");
  expect(pickedSize).toContain("width:240px !important");
  expect(pickedSize).toContain("min-height:48px !important");
  expect(rule("small")).toContain(`color:rgb(${small})`);
  expect(group?.querySelector('span[aria-label="Option A"] small')?.textContent).toBe("my pick");
  expect(result.querySelector("script")).toBeNull();
  expect(live.documentElement.outerHTML).toBe(beforeRequest);
  expect(document.querySelector('iframe[aria-hidden="true"]')).toBeNull();
});

it.each([
  { label: "app forced light while system is dark", forced: "light" as const, system: "dark" as const, expected: "light" as const },
  { label: "app forced dark while system is light", forced: "dark" as const, system: "light" as const, expected: "dark" as const },
  { label: "app matching light system", forced: undefined, system: "light" as const, expected: "light" as const },
  { label: "app matching dark system", forced: undefined, system: "dark" as const, expected: "dark" as const },
])("follows the app theme for page background, text and choice buttons ($label)", async ({ forced, system, expected }) => {
  let systemNow: Scheme = system;
  stubSystemScheme(() => systemNow);
  if (forced) document.documentElement.dataset.theme = forced;
  else delete document.documentElement.dataset.theme;

  const client = {
    visuals: vi.fn(), answerVisual: vi.fn(), dismissVisual: vi.fn(),
    keepVisual: vi.fn(), unkeepVisual: vi.fn(), markVisualRead: vi.fn(),
    visualPage: async () => themedPageHtml,
  };
  const row: VisualDTO = { ...visual, choices: [visual.choices![0]] };
  render(<>
    <style>{`:root { ${APP_TOKENS.dark} } :root[data-theme="light"] { ${APP_TOKENS.light} }`}</style>
    <VisualReader client={client} visual={row} onBack={() => {}} onAnswered={() => {}} />
  </>);
  const frame = await screen.findByTitle<HTMLIFrameElement>(row.title);
  const doc = frame.contentDocument!;
  doc.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
  installBrowserStyles(doc, () => systemNow);
  fireEvent.load(frame);

  const expectedColors = {
    light: { pageBg: "rgb(251, 251, 250)", text: "rgb(29, 29, 31)", buttonBg: "rgb(255, 255, 255)" },
    dark: { pageBg: "rgb(24, 24, 26)", text: "rgb(236, 236, 238)", buttonBg: "rgb(32, 32, 35)" },
  };
  const check = (scheme: Scheme) => {
    const view = doc.defaultView!;
    const body = view.getComputedStyle(doc.body);
    const button = view.getComputedStyle(doc.querySelector<HTMLButtonElement>('[data-option="A"]')!);
    expect(body.backgroundColor).toBe(expectedColors[scheme].pageBg);
    expect(body.color).toBe(expectedColors[scheme].text);
    expect(button.backgroundColor).toBe(expectedColors[scheme].buttonBg);
    expect(button.color).toBe(expectedColors[scheme].text);
  };

  check(expected);

  // Switching the app theme live updates the already-loaded inline visual in place.
  const next: Scheme = expected === "light" ? "dark" : "light";
  await act(async () => {
    document.documentElement.dataset.theme = next;
    await Promise.resolve();
  });
  check(next);
});

it("overrides :root color-scheme !important with the app theme in a dark app and restores priority on undo", async () => {
  stubSystemScheme(() => "light");
  document.documentElement.dataset.theme = "dark";
  const html = `
    <style>
      :root { color-scheme: only light !important; }
      body { background: Canvas; color: CanvasText; }
    </style>
    <fieldset data-choice="first">
      <legend>First question</legend>
      <button data-option="A">Option A</button>
    </fieldset>
  `;
  const client = {
    visuals: vi.fn(), answerVisual: vi.fn(), dismissVisual: vi.fn(),
    keepVisual: vi.fn(), unkeepVisual: vi.fn(), markVisualRead: vi.fn(),
    visualPage: async () => html,
  };
  const row: VisualDTO = { ...visual, choices: [visual.choices![0]] };
  render(<>
    <style>{`:root { ${APP_TOKENS.dark} } :root[data-theme="light"] { ${APP_TOKENS.light} }`}</style>
    <VisualReader client={client} visual={row} onBack={() => {}} onAnswered={() => {}} />
  </>);
  const frame = await screen.findByTitle<HTMLIFrameElement>(row.title);
  const doc = frame.contentDocument!;
  doc.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
  installBrowserStyles(doc, () => "light");
  fireEvent.load(frame);

  const view = doc.defaultView!;
  expect(view.getComputedStyle(doc.documentElement).colorScheme).toBe("dark");
  expect(doc.documentElement.style.getPropertyPriority("color-scheme")).toBe("important");
  expect(view.getComputedStyle(doc.body).backgroundColor).toBe("rgb(18, 18, 18)");
  expect(view.getComputedStyle(doc.body).color).toBe("rgb(255, 255, 255)");
  const button = view.getComputedStyle(doc.querySelector<HTMLButtonElement>('[data-option="A"]')!);
  expect(button.backgroundColor).toBe("rgb(18, 18, 18)");
  expect(button.color).toBe("rgb(255, 255, 255)");

  // forceScheme restores both a prior color-scheme value and its !important priority on undo.
  doc.documentElement.style.setProperty("color-scheme", "only light", "important");
  const undo = forceScheme(doc, "dark");
  expect(doc.documentElement.style.getPropertyValue("color-scheme")).toBe("dark");
  expect(doc.documentElement.style.getPropertyPriority("color-scheme")).toBe("important");
  undo();
  expect(doc.documentElement.style.getPropertyValue("color-scheme")).toBe("only light");
  expect(doc.documentElement.style.getPropertyPriority("color-scheme")).toBe("important");
});
