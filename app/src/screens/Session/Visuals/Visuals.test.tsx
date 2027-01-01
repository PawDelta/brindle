import { connectDaemon, renderApp, inTestStore, trackedSync as startSync } from "../../../test/harness";
import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Profiler, useState } from "react";
import { listen } from "@tauri-apps/api/event";
import App from "../../../App";
import { DaemonClient, DaemonError, type AccountInfo, type Plan, type PlanVerdict, type VisualDTO } from "../../../api/client";
import { ONBOARDED_KEY } from "../../../api/providers";
import type { InboxItemDTO, SessionDTO } from "../../../api/schema";
import { createAppStore } from "../../../store/store";
import { libraryChanged } from "../../../store/libraryReader";
import { FakeDaemon } from "../../../test/fakeDaemon";
import { REPO, question, root, waiting } from "../../../test/fixtures";
import dockChoicesHtml from "../../../test/fixtures/choices-test.html?raw";
import publishedChoicesHtml from "../../../test/fixtures/v_bfc81230923b.html?raw";
import type { PlanDocClient, PlansClient, VisualsClient } from "./client";
import { atPhase, versionReply } from "../../../test/planSteps";
import { VisualFrame, inertSource, inlineStyles, paintsOneScheme, type VisualFrameProps, type VisualSource } from "./frame";
import { PARKED, closeParkedVisuals, themeMessage } from "./NativeFrame";
// The page's side of the app theme, the very file the prelude embeds (visual_scheme.rs).
import pageScript from "../../../../src-tauri/src/visual_theme.js?raw";
import { StoreContext } from "../../../store/useStore";
import { VisualReader } from "./VisualReader";
import { LibraryDesign } from "./LibraryDesign";
import { KeptVisuals } from "../../Knowledge/KeptVisuals";
import { VisualsButton } from "./VisualsButton";
import { useVisuals } from "./useVisuals";
import { OfferChip } from "./OfferChip";
import { VisualsSetting } from "../../Settings/VisualsSetting";
import { visualsGate, withTypedWords, withVisualInput } from "./terminalInput";

vi.mock("../../../components/PtyTerminal", () => import("../../../test/panes"));
const native = vi.hoisted(() => ({
  enabled: false,
  invoke: vi.fn(),
  events: new Map<string, (event: { payload: unknown }) => void>(),
}));
vi.mock("@tauri-apps/api/core", async (original) => ({ ...await original<typeof import("@tauri-apps/api/core")>(), isTauri: () => native.enabled, invoke: native.invoke }));
vi.mock("@tauri-apps/api/event", () => ({ listen: vi.fn(async (name: string, handler: (event: { payload: unknown }) => void) => {
  native.events.set(name, handler);
  return () => { if (native.events.get(name) === handler) native.events.delete(name); };
}) }));

const drops = vi.hoisted(() => ({ handle: (_event: unknown) => {}, clipboard: (): Promise<unknown[]> => Promise.resolve([]) }));
vi.mock("../../../api/attachments", async (original) => ({
  ...await original<typeof import("../../../api/attachments")>(),
  clipboardAttachments: () => drops.clipboard(),
  listenForDrops: async (handle: typeof drops.handle) => { drops.handle = handle; return () => {}; },
}));

const now = Date.now() / 1000;
const visual: VisualDTO = {
  id: "v_8f2c",
  session: "sup1",
  title: "Release flow",
  by: "supervisor",
  kind: "visual",
  rev: 2,
  question: "Which flow should 0.6.2 use?",
  options: [
    { id: "A", label: "A · Tag first" },
    { id: "B", label: "B · Gate on CI" },
  ],
  answer: null,
  kept: false,
  unread: true,
  created_at: now - 60,
};
const answered: VisualDTO = { ...visual, id: "v_old", title: "Old pick", answer: { option: "A", note: "", at: now }, unread: false };

beforeEach(() => {
  localStorage.clear();
  localStorage.setItem(ONBOARDED_KEY, "1");
  native.invoke.mockReset();
});
afterEach(async () => {
  cleanup();
  vi.useRealTimers();
  // A reader that just went parks its page a few awaits later: let it, then close every one.
  await new Promise((settled) => setTimeout(settled));
  closeParkedVisuals();
  native.enabled = false;
  native.events.clear();
  document.documentElement.style.removeProperty("--canvas");
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

describe("visuals", () => {
  async function openPublishedChoices(onBack = () => {}, inlineHtml = publishedChoicesHtml) {
    const row: VisualDTO = {
      id: "v_bfc81230923b", session: "a89ea94c", by: "a89ea94c", kind: "visual", rev: 1,
      title: "Two questions", question: "New model versions: who switches routing over?",
      answer: null, answered_in_chat: false, kept: false, unread: false, created_at: 1795453531.8060968,
      answer_agent_id: "a89ea94c", accepts_files: true, holding: 0,
      choices: [
        { id: "bumps", question: "New model versions: who switches routing over?", options: [
          { id: "me", label: "You do it, as a small task each time", detail: null },
          { id: "brindle", label: "brindle does it by itself", detail: null },
        ] },
        { id: "flag", question: "Warn when a routing override names a missing or outdated profile?", options: [
          { id: "yes", label: "Yes, warn me", detail: null },
          { id: "no", label: "No", detail: null },
        ] },
      ],
    };
    return openInlineChoices(row, inlineHtml, onBack);
  }

  async function openInlineChoices(row: VisualDTO, html = dockChoicesHtml, onBack = () => {}) {
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url) =>
      String(url).endsWith(`/visuals/${row.id}/r/${row.rev}`) ? new Response(html)
        : new Response(JSON.stringify([{ ...row, options: null }])) });
    const [visual] = await client.visuals(row.session);
    render(<VisualReader client={client} visual={visual} onBack={onBack} onAnswered={() => {}} />);
    const frame = await screen.findByTitle<HTMLIFrameElement>(row.title);
    const doc = frame.contentDocument!;
    doc.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
    // jsdom does not enforce iframe sandbox flags. Older WebKit suppresses even the
    // parent's callbacks when the target document has the sandboxed scripts flag.
    if (!frame.getAttribute("sandbox")?.split(/\s+/).includes("allow-scripts")) {
      const suppress = (event: Event) => event.stopImmediatePropagation();
      doc.addEventListener("click", suppress, { capture: true });
      doc.addEventListener("keydown", suppress, { capture: true });
    }
    fireEvent.load(frame);
    return doc;
  }

  const dockChoices: VisualDTO = {
    ...visual, options: undefined, choices: [
      { id: "dock", question: "After today's update, how many brindle icons are in your Dock?",
        options: [{ id: "one", label: "One" }, { id: "two", label: "Two" }] },
      { id: "astra", question: "Move the last October profile (developer-codex-heavy, GPT‑6 Astra) aside?",
        options: [{ id: "yes", label: "Yes, move it aside" }, { id: "no", label: "No, keep it" }] },
      { id: "worked", question: "Did clicking these buttons work?",
        options: [{ id: "yes", label: "Yes" }, { id: "no", label: "No" }] },
    ],
  };

  it("preserves the inline option's existing text without appending a second label", async () => {
    const doc = await openInlineChoices(dockChoices);
    const option = doc.querySelector('[data-choice="dock"] [data-option="one"]')!;
    const original = new DOMParser().parseFromString(dockChoicesHtml, "text/html");
    expect(option.textContent).toBe(original.querySelector('[data-choice="dock"] [data-option="one"]')!.textContent);
  });

  it("uses the inline fieldset's existing legend without adding another heading", async () => {
    const doc = await openInlineChoices(dockChoices);
    expect(doc.querySelectorAll('[data-choice="dock"] :is(legend,h1,h2,h3,h4,h5,h6,[role="heading"])')).toHaveLength(1);
  });

  it("shows a checked inline option with a border and without a selection outline", async () => {
    const doc = await openInlineChoices(dockChoices);
    const option = doc.querySelector<HTMLButtonElement>('[data-choice="dock"] [data-option="one"]')!;
    const view = doc.defaultView!;
    const unselectedOutline = view.getComputedStyle(option).outline;
    fireEvent.click(option);
    const selectedStyle = view.getComputedStyle(option);
    expect(option.getAttribute("aria-checked")).toBe("true");
    expect(selectedStyle.outline).toBe(unselectedOutline);
    expect(parseFloat(selectedStyle.borderWidth)).toBeGreaterThan(0);
  });

  it("selects both published inline choices under older WebKit's event policy", async () => {
    const doc = await openPublishedChoices();
    const bumps = doc.querySelector('[data-choice="bumps"] [data-option="me"]')!;
    const flag = doc.querySelector('[data-choice="flag"] [data-option="yes"]')!;
    const send = screen.getByTestId<HTMLButtonElement>("visual-send");
    fireEvent.click(bumps);
    expect(bumps.getAttribute("aria-checked")).toBe("true");
    expect(send.disabled).toBe(true);
    fireEvent.click(flag);
    expect(flag.getAttribute("aria-checked")).toBe("true");
    expect(send.disabled).toBe(false);
  });

  it("goes back on Escape from the parent and from a published inline choice", async () => {
    const onBack = vi.fn();
    const doc = await openPublishedChoices(onBack);

    const back = screen.getByTestId("visual-back");
    back.focus();
    fireEvent.keyDown(back, { key: "Escape" });
    expect(onBack).toHaveBeenCalledTimes(1);

    const option = doc.querySelector<HTMLButtonElement>('[data-choice="bumps"] [data-option="me"]')!;
    option.focus();
    fireEvent.keyDown(option, { key: "Escape" });
    expect(onBack).toHaveBeenCalledTimes(2);
  });

  it("keeps author code out of the inline iframe and installs the parent policy first", async () => {
    const html = `<!doctype html><html><head>
      <meta http-equiv="Content-Security-Policy" content="script-src 'unsafe-inline'">
      <meta http-equiv="refresh" content="0;url=#redirect">
      <script>document.documentElement.dataset.scriptRan = 'yes'</script>
      </head><body>
      <fieldset data-choice="bumps">
        <button id="pick" data-option="me" onclick="document.documentElement.dataset.clickRan = 'yes'">Pick</button>
      </fieldset>
      <img id="image" onerror="document.documentElement.dataset.errorRan = 'yes'">
      <a id="link" href="javascript:document.documentElement.dataset.urlRan = 'yes'">Link</a>
      </body></html>`;
    await openPublishedChoices(undefined, html);
    const frame = screen.getByTitle("Two questions") as HTMLIFrameElement;
    const probe = document.body.appendChild(document.createElement("iframe"));
    try {
      const doc = probe.contentDocument!;
      // Parse the actual srcdoc with jsdom's scripting enabled. jsdom does not enforce CSP,
      // so the execution checks exercise sanitization and the policy is checked separately.
      doc.open();
      doc.write("<script>document.documentElement.dataset.canExecute = 'yes'</script>");
      doc.close();
      expect(doc.documentElement.dataset.canExecute).toBe("yes");

      doc.open();
      doc.write(frame.srcdoc);
      doc.close();
      const policy = doc.head.firstChild as HTMLMetaElement;
      expect(policy.httpEquiv.toLowerCase()).toBe("content-security-policy");
      expect(policy.content.split(";").map(directive => directive.trim())).toContain("script-src 'none'");
      expect(Array.from(doc.querySelectorAll("meta"))).toEqual([policy]);
      expect(doc.querySelector("script")).toBeNull();

      const pick = doc.querySelector("#pick")!;
      const image = doc.querySelector("#image")!;
      const link = doc.querySelector("#link")!;
      fireEvent.click(pick);
      fireEvent.error(image);
      expect(pick.hasAttribute("onclick")).toBe(false);
      expect(image.hasAttribute("onerror")).toBe(false);
      expect(link.hasAttribute("href")).toBe(false);
      expect(Object.keys(doc.documentElement.dataset)).toHaveLength(0);
    } finally {
      probe.remove();
    }
  });

  it("selects two inline groups and sends one combined answer", async () => {
    const sent: unknown[] = [];
    const pages: string[] = [];
    const row = { ...visual, options: undefined, choices: [
      { id: "sharing", question: "Access?", options: visual.options! },
      { id: "layout", question: "Layout?", options: visual.options! },
    ] };
    const html = '<fieldset data-choice="sharing"><button data-option="A">Tag</button><button data-option="B">Gate</button></fieldset><fieldset data-choice="layout"><button data-option="A">Tag</button><button data-option="B"><svg viewBox="0 0 100 60"><rect width="100" height="60" fill="#8055c7" /></svg><span class="preview-detail">A preview of the layout</span></button></fieldset><script>parent.postMessage({type:"choice",option:"B"})</script>';
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url, init) => {
      if (String(url).endsWith(`/visuals/${row.id}/r/${row.rev}`)) {
        pages.push(String(url));
        return new Response(html);
      }
      if (String(url).endsWith("/answer")) sent.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({ ...row, answer: { option: null, picks: { sharing: "A", layout: "B" }, at: now } }));
    } });
    const reader = (visual: VisualDTO | null) => <VisualReader client={client} visual={visual} onBack={() => {}} onAnswered={() => {}} />;
    const view = render(reader(null));
    expect(pages).toHaveLength(0);
    view.rerender(reader(row));
    expect(within(screen.getByTestId("visual-sandbox")).getByRole("status")).toBeTruthy();
    const frame = await screen.findByTitle<HTMLIFrameElement>(row.title);
    // jsdom doesn't load srcdoc: install the same inert document, then run the host's load handler.
    frame.contentDocument!.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
    fireEvent.load(frame);
    expect(frame.contentDocument!.querySelector("script")).toBeNull();
    fireEvent.click(frame.contentDocument!.querySelector('[data-choice="sharing"] [data-option="A"]')!);
    expect((screen.getByTestId("visual-send") as HTMLButtonElement).disabled).toBe(true);
    // A disabled Send says which group still needs a pick.
    expect(screen.getByTestId("visual-unpicked").dataset).toMatchObject({ state: "needs-picks", missing: "layout" });
    view.rerender(reader({ ...row, unread: false, choices: structuredClone(row.choices) }));
    expect(screen.getByTestId("visual-unpicked").dataset.missing).toBe("layout");
    expect(pages).toHaveLength(1);
    const richOption = frame.contentDocument!.querySelector('[data-choice="layout"] [data-option="B"]')!;
    const preview = richOption.querySelector("svg rect");
    expect(preview).not.toBeNull();
    expect(richOption.querySelector(".preview-detail")).not.toBeNull();
    fireEvent.click(preview!);
    expect(richOption.getAttribute("aria-checked")).toBe("true");
    expect(screen.queryByTestId("visual-unpicked")).toBeNull();
    fireEvent.change(screen.getByRole("textbox", { name: "Add a note" }), { target: { value: "Keep it simple" } });
    fireEvent.click(screen.getByTestId("visual-send"));
    await waitFor(() => expect(sent).toEqual([{ rev: 2, picks: { sharing: "A", layout: "B" }, note: "Keep it simple" }]));
  });

  it.each(["revision", "visual"])("drops a page response from a previous %s", async (changed) => {
    const row = { ...dockChoices, unread: false };
    const next = changed === "revision" ? { ...row, rev: row.rev + 1 } : { ...row, id: "v_next" };
    let finishOld!: (response: Response) => void;
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url) =>
      String(url).endsWith(`/visuals/${row.id}/r/${row.rev}`)
        ? new Promise<Response>(resolve => { finishOld = resolve; })
        : new Response('<p id="current-page">Current</p>') });
    const reader = (visual: VisualDTO) => <VisualReader client={client} visual={visual} onBack={() => {}} onAnswered={() => {}} />;
    const view = render(reader(row));
    view.rerender(reader(next));
    expect((await screen.findByTitle<HTMLIFrameElement>(next.title)).srcdoc).toContain('id="current-page"');
    await act(async () => { finishOld(new Response('<p id="old-page">Old</p>')); });
    expect(screen.getByTitle<HTMLIFrameElement>(next.title).srcdoc).toContain('id="current-page"');
  });

  it("can load the same choice revision again after a page error", async () => {
    const row = { ...dockChoices, unread: true };
    let available = false;
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async () =>
      available ? new Response(dockChoicesHtml) : new Response(null, { status: 404 }) });
    const markRead = vi.spyOn(client, "markVisualRead").mockResolvedValue(undefined);
    render(<VisualReader client={client} visual={row} onBack={() => {}} onAnswered={() => {}} />);
    await screen.findByRole("alert");
    expect(markRead).not.toHaveBeenCalled();    // never seen, so still unread
    // Hold the frame's own load back, as a slow page would.
    const held = vi.fn((e: Event) => e.stopImmediatePropagation());
    document.addEventListener("load", held, true);
    available = true;
    fireEvent.click(within(screen.getByTestId("visual-sandbox")).getByRole("button", { name: "Try again" }));
    const frame = await screen.findByTitle<HTMLIFrameElement>(row.title);
    expect(frame.srcdoc).toContain('data-choice="dock"');
    await waitFor(() => expect(held).toHaveBeenCalled());
    await act(async () => {});
    document.removeEventListener("load", held, true);
    expect(markRead).not.toHaveBeenCalled();    // fetched, not yet on screen
    fireEvent.load(frame);
    await waitFor(() => expect(markRead).toHaveBeenCalledExactlyOnceWith(row.id, row.rev));
  });
  it("refreshes context after direct messages without replaying a superseded submission", async () => {
    vi.useFakeTimers();
    let context = 1, lastSequence = 0, registrations = 0;
    let invalidatedAt = 0;
    let granted = false, hold = false, holdBeforeSnapshot = false;
    let resolveSnapshot: (() => void) | undefined;
    const seen: string[] = [];
    const open = withVisualInput({
      beginVisualInput: async () => { registrations++; return { generation: 1 }; },
      refreshVisualInput: async (_id, _observer, _expires, _signal, submittedAt) => {
        if (hold && holdBeforeSnapshot) { hold = false; await new Promise<void>(ok => { resolveSnapshot = ok; }); }
        const snapshot = context;
        if (hold) { hold = false; await new Promise<void>(ok => { resolveSnapshot = ok; }); }
        if (submittedAt <= invalidatedAt) throw new Error("superseded submission");
        return { generation: snapshot };
      },
      visualInput: async (_id, text, _expires, _signal, observation) => {
        seen.push(text);
        if (observation?.generation !== context || observation.sequence <= lastSequence || observation.submitted_at <= invalidatedAt) throw new Error("superseded");
        lastSequence = observation.sequence;
        granted = text === "Make a visual";
        return { observed: true };
      },
    }, "codex", () => ({ write() {}, resize() {}, focus() {}, close() {} }));
    const view = open({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    try {
      view.write("Make a visual\r");
      await act(async () => undefined);
      expect(granted).toBe(true);
      context++; // Direct person message: same terminal, new message context.
      view.write("Don't make a visual\r");
      await act(async () => undefined);
      expect(granted).toBe(false);
      expect(registrations).toBe(1);
      view.write("Make a visual\r");
      await act(async () => undefined);
      hold = true;
      view.write("Don't make a visual\r");
      await act(async () => undefined);
      view.write("Make a visual\r");
      await act(async () => undefined);
      await act(async () => resolveSnapshot?.());
      expect(granted).toBe(true);
      expect(seen).toHaveLength(4);
      hold = holdBeforeSnapshot = true;
      view.write("Make a visual\r");
      await act(async () => undefined);
      await act(async () => vi.advanceTimersByTime(10));
      invalidatedAt = Date.now() / 1000;
      context++; granted = false; // A later direct cancellation precedes refresh processing.
      await act(async () => resolveSnapshot?.());
      expect(granted).toBe(false);
      expect(seen).toHaveLength(4);
      await act(async () => vi.advanceTimersByTime(10));
      view.write("Make a visual\r");
      await act(async () => undefined);
      expect(granted).toBe(true);
    } finally { view.close(); vi.useRealTimers(); }
  });

  it.each(["interrupt", "deadline", "cancellation"])("recovers the PTY from pending consent recording on %s", async (how) => {
    vi.useFakeTimers();
    const bytes: string[] = [];
    let signal: AbortSignal | undefined;
    const observations: { generation: number; sequence: number }[] = [];
    const open = withVisualInput({ beginVisualInput: async () => ({ generation: 1 }), refreshVisualInput: async () => ({ generation: 1 }), visualInput: (_id, _text, _expiry, given, observation) => {
      signal ??= given; observations.push(observation!); return new Promise(() => {});
    } }, "codex",
      () => ({ write(data) { bytes.push(data); }, resize() {}, focus() {}, close() {} }));
    const view = open({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    try {
      view.write("hello"); view.write("\r");
      await act(async () => undefined);
      if (how === "interrupt") {
        view.write("\x03"); view.write("more");
        await act(async () => undefined);
        expect(bytes.join("")).toBe("hello\r\x03more");
      } else if (how === "deadline") {
        await act(async () => vi.advanceTimersByTime(1501));
        expect(bytes.join("")).toBe("hello\r");
      } else {
        view.write("Don't make a visual\r");
        await act(async () => undefined);
        expect(observations.map(o => o.sequence)).toEqual([1, 2]);
        expect(observations[1].generation).toBe(observations[0].generation);
        expect(bytes.join("")).toBe("hello\r");
      }
      expect(signal?.aborted).toBe(true);
    } finally { view.close(); vi.useRealTimers(); }
  });

  it("asked_quote: only wholly typed input counts as typed, and a hook CLI's typed words are vouched for before Enter", async () => {
    const typed: (boolean | undefined)[] = [];
    const observed = withVisualInput({ beginVisualInput: async () => ({ generation: 1 }), refreshVisualInput: async () => ({ generation: 1 }), visualInput: async (_id, _text, _expiry, _signal, observation) => {
      typed.push(observation?.typed);
      return { observed: true };
    } }, "codex", () => ({ write() {}, resize() {}, focus() {}, close() {} }))({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    const send = async (...writes: string[]) => { writes.forEach(data => observed.write(data)); await act(async () => undefined); };
    await send(..."hi!", "\r");
    await send("\x1b[200~hi there\x1b[201~", "\r");
    await send("hi there, pasted\r");
    await send("render first", "\r");   // an unbracketed paste, its Enter a separate write
    await send(..."ok", "\r");
    expect(typed).toEqual([true, false, false, false, true]);

    const bytes: string[] = [], words: (string | null)[] = [], typedFlags: (boolean | undefined)[] = [];
    let answer: { ok(): void; fail(): void } | undefined;
    const hooked = withTypedWords({ visualTypedWords: (_id, text, _expiry, _submitted, _signal, typed) => { words.push(text); typedFlags.push(typed); return new Promise((ok, no) => {
      answer = { ok: () => ok({ observed: true }), fail: () => no(new Error("refused")) };
    }); } }, "claude", () => ({ write(data) { bytes.push(data); }, resize() {}, focus() {}, close() {} }))({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    [..."hi", "\r"].forEach(data => hooked.write(data));
    expect(words).toEqual(["hi"]);
    expect(bytes).toEqual(["h", "i"]);          // Enter waits for the report
    await act(async () => answer?.ok());
    expect(bytes.at(-1)).toBe("\r");
    [..."no", "\r"].forEach(data => hooked.write(data));
    await act(async () => answer?.fail());      // a refused report still lets the prompt go, unvouched
    expect(bytes.at(-1)).toBe("\r");
    words.length = 0;
    typedFlags.length = 0;
    hooked.write("\x1b[200~pasted words\x1b[201~");
    hooked.write("\r");
    await act(async () => answer?.ok());
    expect(words).toEqual([null]);              // a paste is never vouched for: reported as not typed
    expect(typedFlags).toEqual([false]);
    expect(bytes.at(-1)).toBe("\r");
    hooked.close();
  });

  it("vouches for an Enter whose words it can't see, typed: an accepted suggestion, never a recalled draft", async () => {
    const reports: [string | null, boolean | undefined][] = [];
    const view = withTypedWords({ visualTypedWords: async (_id, text, _expiry, _submitted, _signal, typed) => { reports.push([text, typed]); return { observed: true }; } }, "claude",
      () => ({ write() {}, resize() {}, focus() {}, close() {} }))({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    const keys = async (...data: string[]) => { data.forEach(d => view.write(d)); await act(async () => undefined); };
    await keys("\r");                              // Enter on an empty box sends the CLI's suggestion
    await keys("\t", ..."please", "\r");           // Tab took the suggestion, then more typing
    await keys("\x1b[A", "\r");                    // history: maybe a pasted draft
    await keys("\x1bOA", "\r");
    await keys(..."render it", "\r");
    expect(reports).toEqual([[null, true], [null, true], [null, false], [null, false], ["render it", true]]);
  });

  it("test_typed_message_backs_a_visual: typing is reported while /meta fails, is pending or says off, and never as a tail", async () => {
    let clock = 0;
    const replies: ((v: { visuals: boolean }) => void)[] = [];
    let fail = true;
    const meta = () => fail ? Promise.reject(new Error("busy")) : new Promise<{ visuals: boolean }>(ok => { replies.push(ok); });
    const gate = visualsGate({ meta }, () => clock);
    const words: (string | null)[] = [];
    const view = withTypedWords({ visualTypedWords: async (_id, text) => { words.push(text); return { observed: true }; } }, "claude",
      () => ({ write() {}, resize() {}, focus() {}, close() {} }), gate.enabled)({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    const type = async (text: string, enter = true) => { [...text, ...(enter ? ["\r"] : [])].forEach(c => view.write(c)); await act(async () => undefined); };
    await type("failed answer");                    // a failed answer is not "off"
    fail = false;
    clock = 6000;
    await type("pending answer");                   // asks again; the answer is slow
    replies[0]!({ visuals: false });
    await type("", false);
    expect(gate.enabled()).toBe(false);
    await type("r", false);                        // off: begun, not reported
    clock = 12000;
    await type("ender first", false);               // asks again, still off at this key
    await type("");                                 // sent while that answer is still pending
    expect(replies).toHaveLength(2);                // one request at a time
    replies[1]!({ visuals: false });
    await type("", false);
    clock = 18000;
    fail = true;
    await type("a", false);                         // a re-check of "off" that fails leaves it unknown
    await type("nother");
    expect(words).toEqual(["failed answer", "pending answer", "render first", "another"]);   // never the tail "ender first"
  });

  it("observes Codex PTY submissions before forwarding Enter, including edits, pastes and uncertain history", async () => {
    const submitted: string[] = [], bytes: string[] = [];
    let recorded: (() => void) | undefined;
    const open = withVisualInput({ beginVisualInput: async () => ({ generation: 1 }), refreshVisualInput: async () => ({ generation: 1 }), visualInput: async (_id, text) => {
      submitted.push(text);
      await new Promise<void>(ok => { recorded = ok; });
      return { observed: true };
    } }, "codex", () => ({ write(data) { bytes.push(data); }, resize() {}, focus() {}, close() {} }));
    const view = open({ server: null, target: "%1" }, { cols: 80, rows: 24 }, { onData() {}, onExit() {}, onError() {} });
    view.write("Make a visualx");
    view.write("\x7f\r");
    await act(async () => undefined);
    expect(submitted).toEqual(["Make a visual"]);
    expect(bytes.join("")).not.toContain("\r");
    await act(async () => recorded?.());
    view.write("\x1b[200~Compare choices.\nPlease make a visual.\x1b[201~\r");
    await act(async () => undefined);
    expect(submitted.at(-1)).toBe("Compare choices.\nPlease make a visual.");
    await act(async () => recorded?.());
    view.write("\x1b[A\r");
    await act(async () => undefined);
    view.write("\r"); view.write("y\r");
    await act(async () => undefined);
    expect(submitted).toHaveLength(3);
    expect(submitted.at(-1)).toBe("y");
    await act(async () => recorded?.());
    view.write("2\r");
    await act(async () => undefined);
    expect(submitted.at(-1)).toBe("2");
    await act(async () => recorded?.());
    expect(bytes.join("")).toContain("\x1b[A\r");
    view.write("Make a visual");
    view.write("\n"); // Ctrl+J inserts a draft newline rather than submitting.
    await act(async () => undefined);
    expect(submitted).toHaveLength(4);
    expect(bytes.at(-1)).toBe("\n");
    view.write("only if I ask later\r");
    await act(async () => undefined);
    expect(submitted).toHaveLength(5);
    expect(submitted.at(-1)).toBe("Make a visual\nonly if I ask later");
    await act(async () => recorded?.());
    for (const edit of ["\x1b[H", "\x05"]) {
      view.write(`Make a visual\n${edit}only if I ask later\r`);
      await act(async () => undefined);
      expect(submitted).toHaveLength(5);
    }
    view.close();
  });

  it("drops stale offer reads across sessions, dismisses and expires offers", async () => {
    vi.useFakeTimers();
    const store = createAppStore();
    const offer = { id: "o_1", kind: "layout", counts: {}, expires_at: Date.now() / 1000 + 5 };
    let oldRead: (value: typeof offer) => void = () => undefined;
    const decisions: boolean[] = [];
    const client = {
      visualOffer: async (root: string) => root === "old" ? new Promise<typeof offer>(ok => { oldRead = ok; }) : root === "empty" ? null : root === "confirm" ? { ...offer, id: "r_1", kind: "request", confirmation: "plan", expires_at: Date.now() / 1000 + 1800 } : offer,
      resolveVisualOffer: async (_root: string, _id: string, accept: boolean) => { decisions.push(accept); return { accepted: accept }; },
    };
    const chip = (root: string) => <StoreContext.Provider value={store}><OfferChip client={client} root={root} /></StoreContext.Provider>;
    const view = render(chip("old"));
    view.rerender(chip("empty"));
    await act(async () => { oldRead(offer); });
    await act(async () => vi.advanceTimersByTime(2000));
    expect(screen.queryByRole("button")).toBeNull();
    view.rerender(chip("current"));
    await act(async () => undefined);
    await act(async () => vi.advanceTimersByTime(2000));
    await act(async () => fireEvent.click(screen.getByRole("button", { name: "Not now" })));
    expect(decisions).toEqual([false]);
    view.rerender(chip("expiry"));
    await act(async () => undefined);
    await act(async () => vi.advanceTimersByTime(2000));
    expect(screen.queryByRole("button")).toBeNull();
    // The person's own request needs no confirmation: an older engine's request card renders nothing.
    view.rerender(chip("confirm"));
    await act(async () => undefined);
    await act(async () => vi.advanceTimersByTime(2000));
    expect(screen.queryByRole("button")).toBeNull();
    expect(decisions).toEqual([false]);
  });

  it("delays offers while typing, preserves focus and permits keyboard acceptance; setting saves independently", async () => {
    vi.useFakeTimers();
    const store = createAppStore();
    const accepted: boolean[] = [];
    const offer = { id: "o_1", kind: "options", counts: { options: 3, attributes: 4 }, expires_at: Date.now() / 1000 + 1800 };
    let mode: "on" | "off" = "off";
    const client = {
      visualOffer: async () => offer,
      resolveVisualOffer: async (_root: string, _offer: string, accept: boolean) => { accepted.push(accept); return { accepted: accept }; },
      userSettings: async () => ({ claude_permission_mode: "default" as const, visuals: mode }),
      patchUserSettings: async (body: { visuals?: "on" | "off" }) => { mode = body.visuals!; return client.userSettings(); },
    };
    render(inTestStore(<><textarea aria-label="chat" /><OfferChip client={client} root="sup1" /><VisualsSetting client={client} /></>, store));
    await act(async () => undefined);
    const chat = screen.getByRole("textbox");
    chat.focus();
    await act(async () => vi.advanceTimersByTime(1500));
    fireEvent.keyDown(chat, { key: "a" });
    await act(async () => vi.advanceTimersByTime(1500));
    expect(screen.queryByRole("button", { name: "Make a visual?" })).toBeNull();
    await act(async () => vi.advanceTimersByTime(500));
    expect(document.activeElement).toBe(chat);
    const chip = screen.getByRole("button", { name: "Make a visual?" });
    chip.focus();
    fireEvent.keyDown(chip, { key: "Tab" });
    expect(document.activeElement).toBe(chip);
    await act(async () => fireEvent.click(chip));
    expect(accepted).toEqual([true]);
    expect(screen.queryByRole("button", { name: "Make a visual?" })).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("switch", { name: "Docs" })));
    expect(mode).toBe("on");
    expect(screen.getByRole("switch").getAttribute("aria-checked")).toBe("true");
  });

  it("hosts the native page at the content bounds, relays choices and theme, and closes across reader lifecycles", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    let bounds = { x: 120, y: 90, width: 600, height: 400 };
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({ ...bounds, top: bounds.y, left: bounds.x, right: bounds.x + bounds.width, bottom: bounds.y + bounds.height, toJSON() {} }));
    const layouts: (() => void)[] = [];
    vi.stubGlobal("ResizeObserver", class {
      constructor(layout: () => void) { layouts.push(layout); }
      observe() {}
      disconnect() {}
    });
    native.invoke.mockReset().mockImplementation(async (command) => command === "visual_open" ? "visual:v_8f2c:r2" : undefined);
    const client = new FakeDaemon().client();
    const answer = vi.spyOn(client, "answerVisual").mockResolvedValue({ ...visual, answer: { option: "B", note: "", at: now } });
    function Reader({ shown = true, rev = 2 }) {
      return shown ? <VisualReader client={client} visual={{ ...visual, unread: false, rev }} onBack={() => view.rerender(<Reader shown={false} />)} onAnswered={() => {}} /> : <div>Chat</div>;
    }
    const view = render(<Reader />);
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", { id: visual.id, rev: 2, bounds }));
    bounds = { x: 40, y: 100, width: 780, height: 300 };
    await act(async () => layouts.forEach((layout) => layout()));
    expect(native.invoke).toHaveBeenCalledWith("visual_set_bounds", { label: "visual:v_8f2c:r2", bounds });
    const deliver = (name: string, payload: unknown) => act(() => native.events.get(name)!({ payload }));
    const delivery = { label: "visual:v_8f2c:r2", visual: { kind: "revision", id: visual.id, rev: 2 }, message: { type: "choice", option: "B" } };
    deliver("visual:message", { ...delivery, visual: { ...delivery.visual, rev: 1 } });
    expect((screen.getByTestId("visual-send") as HTMLButtonElement).disabled).toBe(true);
    deliver("visual:message", delivery);
    expect(screen.getByRole("radio", { name: "B · Gate on CI" }).getAttribute("aria-checked")).toBe("true");
    expect(answer).not.toHaveBeenCalled();
    document.documentElement.style.setProperty("--canvas", "#123456");
    deliver("visual:loaded", { ...delivery, event: "loaded" });
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_post", { label: delivery.label, message: expect.objectContaining({ type: "brindle.theme", vars: expect.objectContaining({ "--canvas": "#123456" }) }) }));
    document.documentElement.style.setProperty("--canvas", "#abcdef");
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_post", { label: delivery.label, message: expect.objectContaining({ vars: expect.objectContaining({ "--canvas": "#abcdef" }) }) }));
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_snapshot", { label: delivery.label, attempt: expect.any(Number) }));
    const { attempt } = native.invoke.mock.calls.find(([command]) => command === "visual_snapshot")![1] as { attempt: number };
    deliver("visual:message", { ...delivery, message: { type: "brindle.snapshot", attempt, html: "<html><body>Flow</body></html>" } });
    const menu = await screen.findByRole("group", { name: "Export as" });
    // The menu is an overlay: its wrapper is absolutely positioned under the Export button. The layout box is checked in the browser (app/shots/visuals-shots.mjs), since jsdom has no layout.
    expect(menu.closest(".absolute")).not.toBeNull();
    // The native page steps aside so the menu shows.
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_set_bounds", { label: delivery.label, bounds: { ...bounds, width: 0, height: 0 } }));
    fireEvent.click(screen.getByRole("button", { name: "Export" }));
    await waitFor(() => expect(native.invoke).toHaveBeenLastCalledWith("visual_set_bounds", { label: delivery.label, bounds }));
    fireEvent.click(screen.getByTestId("visual-send"));
    await waitFor(() => expect(answer).toHaveBeenCalledWith(visual.id, 2, "B", ""));
    // The reader goes: its page is parked out of sight, for the next open of this revision.
    await waitFor(() => expect(native.invoke).toHaveBeenLastCalledWith("visual_set_bounds", { label: delivery.label, bounds: { ...bounds, width: 0, height: 0 } }));
    expect(native.events.size).toBe(0);
    // A revision change and a screen switch while the native open is still pending.
    let opened!: (label: string) => void;
    native.invoke.mockImplementation((command) => command === "visual_open" ? new Promise<string>((resolve) => { opened = resolve; }) : Promise.resolve());
    view.rerender(<Reader rev={3} />);
    await waitFor(() => expect(opened).toBeTypeOf("function"));
    view.rerender(<Reader shown={false} />);
    await act(async () => opened("visual:v_8f2c:r3"));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_set_bounds", { label: "visual:v_8f2c:r3", bounds: { ...bounds, width: 0, height: 0 } }));
    native.invoke.mockImplementation(async (command) => command === "visual_open" ? "visual:kept:k_1" : undefined);
    const kept = { kind: "kept", id: "k_1" } as const;
    view.rerender(<VisualFrame source={kept} title="Kept" onMessage={() => {}} />);
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", { id: "k_1", rev: null, bounds }));
    view.rerender(<VisualFrame source={kept} title="Kept" onMessage={() => {}} snapshotRequest={1} />);
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_snapshot", { label: "visual:kept:k_1", attempt: 1 }));
    native.invoke.mockClear();
    let closed!: () => void;
    native.invoke.mockImplementation((command) => command === "visual_close" ? new Promise<void>((resolve) => { closed = resolve; }) : Promise.resolve());
    deliver("visual:failed", { label: "visual:kept:k_1", visual: kept, why: "Blocker unavailable" });
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_close", { label: "visual:kept:k_1" }));
    expect(screen.queryByRole("alert")).toBeNull();
    await act(async () => closed());
    expect(screen.getByRole("alert")).toBeTruthy();
    await act(async () => layouts.forEach((layout) => layout()));
    expect(native.invoke.mock.calls.map(([command]) => command)).toEqual(["visual_close"]);
    // Blocker failure can arrive before the open command returns its child's label.
    native.invoke.mockImplementation((command) => command === "visual_open" ? new Promise<string>((resolve) => { opened = resolve; }) : Promise.resolve());
    opened = undefined!;
    view.rerender(<Reader rev={4} />);
    await waitFor(() => expect(opened).toBeTypeOf("function"));
    native.invoke.mockClear();
    deliver("visual:failed", { ...delivery, label: "visual:v_8f2c:r4", visual: { ...delivery.visual, rev: 4 }, why: "Blocker unavailable" });
    expect(screen.queryByRole("alert")).toBeNull();
    await act(async () => opened("visual:v_8f2c:r4"));
    await waitFor(() => expect(screen.getByRole("alert")).toBeTruthy());
    expect(native.invoke.mock.calls.map(([command]) => command)).toEqual(["visual_close"]);
    view.unmount();
  });

  it("opens the next visual at once, while the one before it is still closing", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    // Nothing but an open ever finishes, so the first visual is never put away: only its own
    // reopening may wait for that.
    native.invoke.mockReset().mockImplementation((command, args) => command === "visual_open"
      ? Promise.resolve(`visual:${(args as { id: string }).id}:r2`)
      : new Promise<void>(() => {}));
    const frame = (id: string) => <VisualFrame source={{ kind: "session", id, rev: 2 }} title={id} onMessage={() => {}} />;
    const view = render(frame("v_first"));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", expect.objectContaining({ id: "v_first" })));
    view.rerender(frame("v_second"));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", expect.objectContaining({ id: "v_second" })));
    view.rerender(frame("v_first"));
    await act(async () => {});
    expect(native.invoke.mock.calls.filter(([command, args]) => command === "visual_open" && (args as { id: string }).id === "v_first")).toHaveLength(1);
    view.unmount();
  });

  it("opens a visual seen a moment ago on its parked page, and closes the oldest past the few kept", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    native.invoke.mockReset().mockImplementation(async (command, args) =>
      command === "visual_open" ? `visual:${(args as { id: string }).id}:r2` : undefined);
    const frame = (id: string) => <VisualFrame source={{ kind: "session", id, rev: 2 }} title={id} onMessage={() => {}} />;
    const opens = (id: string) => native.invoke.mock.calls.filter(([command, args]) => command === "visual_open" && (args as { id: string }).id === id).length;
    const view = render(frame("v_a"));
    await waitFor(() => expect(opens("v_a")).toBe(1));
    view.rerender(<div>Chat</div>);
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_set_bounds", { label: "visual:v_a:r2", bounds: expect.objectContaining({ width: 0, height: 0 }) }));
    view.rerender(frame("v_a"));
    // Shown again where the reader is: no new webview, no page load.
    await waitFor(() => expect(native.invoke).toHaveBeenLastCalledWith("visual_post", expect.objectContaining({ label: "visual:v_a:r2" })));
    expect(opens("v_a")).toBe(1);
    const others = Array.from({ length: PARKED }, (_, i) => `v_${i}`);
    for (const id of others) {
      view.rerender(frame(id));
      await waitFor(() => expect(opens(id)).toBe(1));
    }
    view.rerender(<div>Chat</div>);
    // v_a, then each of the others, went out of sight: the oldest is closed, the rest kept.
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_close", { label: "visual:v_a:r2" }));
    expect(native.invoke.mock.calls.filter(([command]) => command === "visual_close")).toHaveLength(1);
    view.rerender(frame("v_a"));
    await waitFor(() => expect(opens("v_a")).toBe(2));
    view.unmount();
  });

  it("never evicts the parked page of a visual whose reader is coming back to it", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({ x: 0, y: 40, width: 900, height: 600, top: 40, left: 0, right: 900, bottom: 640, toJSON() {} }));
    let hidden!: () => void;
    native.invoke.mockReset().mockImplementation((command, args) => {
      const { id, label, bounds } = args as { id?: string; label?: string; bounds?: { width: number } };
      if (command === "visual_open") return Promise.resolve(`visual:${id}:r2`);
      // D's going out of sight waits until the test lets it.
      if (command === "visual_set_bounds" && label === "visual:v_d:r2" && bounds?.width === 0) return new Promise<void>((resolve) => { hidden = resolve; });
      return Promise.resolve();
    });
    const frame = (id: string) => <VisualFrame source={{ kind: "session", id, rev: 2 }} title={id} onMessage={() => {}} />;
    const opens = (id: string) => native.invoke.mock.calls.filter(([command, args]) => command === "visual_open" && (args as { id: string }).id === id).length;
    const view = render(frame("v_a"));
    await waitFor(() => expect(opens("v_a")).toBe(1));
    for (const id of ["v_b", "v_c", "v_d"]) {
      view.rerender(frame(id));
      await waitFor(() => expect(opens(id)).toBe(1));
    }
    // A, B and C parked; D open. Back to A while A's listeners are still registering.
    const listening = vi.mocked(listen);
    const registering = listening.getMockImplementation()!;
    let registered!: () => void;
    const gate = new Promise<void>((resolve) => { registered = resolve; });
    listening.mockImplementation(async (name, handler) => { await gate; return registering(name, handler); });
    try {
      view.rerender(frame("v_a"));
      await waitFor(() => expect(hidden).toBeTypeOf("function"));
      // D finishes going out of sight first: four parked, one too many, and A is the oldest.
      await act(async () => hidden());
      await act(async () => registered());
    } finally {
      listening.mockImplementation(registering);
    }
    await waitFor(() => expect(native.invoke).toHaveBeenLastCalledWith("visual_post", expect.objectContaining({ label: "visual:v_a:r2" })));
    expect(opens("v_a")).toBe(1);
    expect(native.invoke).not.toHaveBeenCalledWith("visual_close", { label: "visual:v_a:r2" });
    expect(native.invoke).toHaveBeenCalledWith("visual_close", { label: "visual:v_b:r2" });
    view.unmount();
  });

  it("an open native visual steps aside under the reconnect overlay and comes back, the same page, once the engine answers", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    const bounds = { x: 0, y: 40, width: 900, height: 600 };
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({ ...bounds, top: bounds.y, left: bounds.x, right: bounds.width, bottom: bounds.y + bounds.height, toJSON() {} }));
    native.invoke.mockReset().mockImplementation(async (command) => command === "visual_open" ? "visual:v_8f2c:r2" : undefined);
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now - 600, goal: "Ship it" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    vi.spyOn(client, "visuals").mockResolvedValue([visual]);
    vi.spyOn(client, "markVisualRead").mockResolvedValue({ ...visual, unread: false });
    vi.useFakeTimers();
    const store = createAppStore();
    // The stream comes back on the first try after a drop, a second later (the overlay's grace).
    const sync = startSync({ client, store, connect: daemon.connect, backoff: () => 1000 });
    const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    const label = "visual:v_8f2c:r2";
    const lastBounds = () => native.invoke.mock.calls.filter(([command]) => command === "visual_set_bounds").at(-1)?.[1];
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO, sheet: { kind: "visual", id: visual.id } }} />);
    await advance(1000);
    expect(native.invoke).toHaveBeenCalledWith("visual_open", { id: visual.id, rev: 2, bounds });
    expect(lastBounds()).toEqual({ label, bounds });

    // The engine drops: under the overlay the native page takes no room, so it can't show or take input over it.
    daemon.die();
    await advance(0);
    expect(screen.queryByTestId("reconnecting")).toBeNull();
    expect(lastBounds()).toEqual({ label, bounds });
    await advance(1000);
    expect(screen.getByTestId("reconnecting")).toBeTruthy();
    expect(lastBounds()).toEqual({ label, bounds: { ...bounds, width: 0, height: 0 } });

    // Back: the same page takes its room again on the next attempt; it was never closed or opened afresh.
    daemon.revive();
    await advance(1000);
    expect(store.getState().connection).toBe("open");
    expect(screen.queryByTestId("reconnecting")).toBeNull();
    expect(lastBounds()).toEqual({ label, bounds });
    expect(native.invoke.mock.calls.filter(([command]) => command === "visual_open")).toHaveLength(1);
    expect(native.invoke).not.toHaveBeenCalledWith("visual_close", expect.anything());
  });

  async function sessionWithVisuals(visuals: VisualDTO[]) {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    const bounds = { x: 0, y: 40, width: 900, height: 600 };
    vi.spyOn(HTMLElement.prototype, "getBoundingClientRect").mockImplementation(() => ({ ...bounds, top: bounds.y, left: bounds.x, right: bounds.width, bottom: bounds.y + bounds.height, toJSON() {} }));
    native.invoke.mockReset().mockImplementation(async (command, args) =>
      command === "visual_open" ? `visual:${(args as { id: string }).id}:r2` : undefined);
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now - 600, goal: "Ship it" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    vi.spyOn(client, "visuals").mockResolvedValue(visuals);
    vi.spyOn(client, "markVisualRead").mockImplementation(async (id) => ({ ...visuals.find((v) => v.id === id)!, unread: false }));
    vi.useFakeTimers();
    const store = createAppStore();
    const sync = startSync({ client, store, connect: daemon.connect, backoff: () => 1000 });
    const advance = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms); });
    const view = renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    await advance(1000);
    const opens = () => native.invoke.mock.calls.filter(([command]) => command === "visual_open").map(([, args]) => args);
    return { bounds, advance, opens, view };
  }

  it("builds the newest visual not yet opened ahead, and opening it shows that page with no new open", async () => {
    const older = { ...visual, id: "v_older", title: "Older", created_at: now - 3600 };
    const { bounds, advance, opens } = await sessionWithVisuals([older, visual, answered]);
    // The one spare: the newest unread, at no size, before anything is clicked.
    expect(opens()).toEqual([{ id: visual.id, rev: 2, bounds: { x: 0, y: 0, width: 0, height: 0 } }]);
    fireEvent.click(screen.getByTestId("visuals-button"));
    fireEvent.click(within(screen.getByTestId("visuals-panel")).getByText("Release flow"));
    await advance(100);
    expect(native.invoke).toHaveBeenCalledWith("visual_set_bounds", { label: "visual:v_8f2c:r2", bounds });
    expect(opens()).toHaveLength(1);
    expect(native.invoke).not.toHaveBeenCalledWith("visual_close", expect.anything());
  });

  it("closes the spare it built when the session view goes without opening it", async () => {
    const { advance, opens, view } = await sessionWithVisuals([visual]);
    expect(opens()).toHaveLength(1);
    view.unmount();
    await advance(0);
    expect(native.invoke).toHaveBeenCalledWith("visual_close", { label: "visual:v_8f2c:r2" });
  });

  it("shows the docs button during queued reads and immediately on reopen", async () => {
    let client = new FakeDaemon().client();
    const reads: ((rows: VisualDTO[]) => void)[] = [];
    vi.spyOn(client, "visuals").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    const store = createAppStore();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_owner" } as AccountInfo });
    function Docs() {
      const { visuals, expected } = useVisuals(client, visual.session);
      return <VisualsButton visuals={visuals} expected={expected} onOpen={() => {}} />;
    }
    const task = (id: number) => act(async () => store.dispatch({
      type: "stream", message: { type: "event", id, ts: now, kind: "task.queued", repo_root: REPO,
        root_id: "another-session", agent_id: null, workspace_id: null, task_id: `t_${id}`, payload: {} },
    }));
    const open = () => render(inTestStore(<Docs />, store));
    const first = open();
    await act(async () => {});
    expect(screen.queryByTestId("visuals-button")).toBeNull();
    await task(1);
    await act(async () => store.dispatch({ type: "snapshot", workspaces: [] }));
    await task(2);

    await act(async () => reads[0]([visual]));
    expect(screen.queryByTestId("visuals-button")).toBeTruthy();
    expect(reads).toHaveLength(2);

    await task(3);
    await task(4);
    expect(reads).toHaveLength(2);
    await act(async () => reads[1]([{ ...visual, unread: false }]));
    expect(screen.queryByRole("img", { name: /^(holding|unread)$/ })).toBeNull();
    expect(reads).toHaveLength(3);
    await act(async () => reads[2]([]));
    expect(screen.queryByTestId("visuals-button")).toBeNull();
    expect(reads).toHaveLength(3);

    await task(5);
    await act(async () => reads[3]([{ ...visual, unread: false }]));
    await task(6);
    first.unmount();
    open();
    // The way in is there, with nothing of the docs until the engine says this sign-in may still see them.
    fireEvent.click(screen.getByTestId("visuals-button"));
    expect(within(screen.getByTestId("visuals-panel")).queryAllByRole("button")).toHaveLength(0);
    expect(screen.getByTestId("visuals-panel").textContent).not.toContain(visual.title);
    expect(screen.queryByTestId("visuals-dot")).toBeNull();
    await act(async () => reads[4]([visual]));
    expect(screen.queryByTestId("visuals-dot")).toBeNull();
    expect(reads).toHaveLength(6);
    // The app is opened again: a new client, and the same session's button at once.
    await act(async () => reads[5]([visual]));
    cleanup();
    client = new FakeDaemon().client();
    vi.spyOn(client, "visuals").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    open();
    expect(screen.queryByTestId("visuals-button")).toBeTruthy();
    await act(async () => {});
    fireEvent.click(screen.getByTestId("visuals-button"));
    await act(async () => reads[6]([]));
    expect(screen.queryByTestId("visuals-button")).toBeNull();
    // The menu left with its button, so Escape is the page's again.
    expect(fireEvent.keyDown(window, { key: "Escape" })).toBe(true);
  });

  it("keeps loaded visuals through a transient failure and clears them when the session is unavailable", async () => {
    const client = new FakeDaemon().client();
    const read = vi.spyOn(client, "visuals").mockResolvedValue([visual]);
    const store = createAppStore();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_owner" } as AccountInfo });
    const open = () => renderHook(() => useVisuals(client, visual.session), {
      wrapper: ({ children }) => inTestStore(children, store),
    });
    let view = open();
    await act(async () => {});
    expect(view.result.current.visuals).toEqual([visual]);

    read.mockRejectedValueOnce(new DaemonError("busy", "Read lane busy", 503));
    await act(async () => view.result.current.reload());
    expect(view.result.current.visuals).toEqual([visual]);

    for (const [code, status] of [["locked", 403], ["not_found", 404], ["http", 404]] as const) {
      read.mockRejectedValueOnce(new DaemonError(code, "Unavailable", status));
      await act(async () => view.result.current.reload());
      expect(view.result.current).toMatchObject({ visuals: null, expected: false });
      view.unmount();
      view = open();
      expect(view.result.current.visuals).toBeNull();
      await act(async () => {});
      expect(view.result.current.visuals).toEqual([visual]);
    }
  });

  it.each([["reopened", true], ["never read", false]])("offers a way to load the docs again when the first read of a %s session fails", async (_, reopened) => {
    const client = new FakeDaemon().client();
    const read = vi.spyOn(client, "visuals").mockResolvedValue([visual]);
    const store = createAppStore();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_owner" } as AccountInfo });
    function Docs() {
      const { visuals, expected, failed, reload } = useVisuals(client, visual.session);
      return <VisualsButton visuals={visuals} expected={expected} failed={failed} onRetry={reload} onOpen={() => {}} />;
    }
    if (reopened) {
      const first = render(inTestStore(<Docs />, store));
      await screen.findByTestId("visuals-button");
      first.unmount();
    }

    read.mockRejectedValueOnce(new DaemonError("busy", "Read lane busy", 503));
    render(inTestStore(<Docs />, store));
    fireEvent.click(await screen.findByTestId("visuals-button"));
    const panel = within(screen.getByTestId("visuals-panel"));
    await panel.findByRole("alert");
    fireEvent.click(panel.getByRole("button"));
    expect(await panel.findByTestId(`visual-row-${visual.id}`)).toBeTruthy();
    expect(panel.queryByRole("alert")).toBeNull();
  });

  it("starts reading a new session, client or account while the previous read is still pending", async () => {
    const client = new FakeDaemon().client();
    const otherClient = new FakeDaemon().client();
    const reads: ((rows: VisualDTO[]) => void)[] = [];
    for (const source of [client, otherClient]) {
      vi.spyOn(source, "visuals").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    }
    const store = createAppStore();
    store.dispatch({ type: "account", account: { signed_in: true, subject: "u_owner" } as AccountInfo });
    const { result, rerender } = renderHook(({ source, session }) => useVisuals(source, session), {
      initialProps: { source: client, session: visual.session },
      wrapper: ({ children }) => inTestStore(children, store),
    });
    await act(async () => {});
    await act(async () => rerender({ source: client, session: "other" }));
    await act(async () => rerender({ source: otherClient, session: "other" }));
    expect(reads).toHaveLength(3);

    const other = { ...visual, id: "v_other", session: "other" };
    await act(async () => reads[2]([other]));
    await act(async () => reads[1]([{ ...other, id: "v_old_client" }]));
    await act(async () => reads[0]([visual]));
    expect(result.current.visuals).toEqual([other]);

    await act(async () => store.dispatch({ type: "account", account: { signed_in: true, subject: "u_other" } as AccountInfo }));
    expect(result.current).toMatchObject({ visuals: null, expected: false });
    expect(reads).toHaveLength(4);
    await act(async () => reads[3]([]));
    expect(result.current.visuals).toEqual([]);

    // Each of these has docs in this session; the next one's list is pending, and says nothing of the last one's.
    const org = (id: string) => ({ orgs: [{ id, current: true }] });
    for (const account of [{ signed_in: false }, { signed_in: true, email: "a@example.com" }, { signed_in: true, email: "b@example.com" },
      { signed_in: true, subject: "u_two", ...org("o_1") }, { signed_in: true, subject: "u_two", ...org("o_2") }]) {
      await act(async () => store.dispatch({ type: "account", account: account as AccountInfo }));
      expect(result.current).toMatchObject({ visuals: null, expected: false });
      await act(async () => reads.at(-1)!([other]));
      expect(result.current.visuals).toEqual([other]);
    }
  });

  it("pins a plan and lights its dot once tasks queue behind it, from the task event alone", async () => {
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now };
    const plan: VisualDTO = { ...visual, id: "v_plan", kind: "plan", title: "Bulk invite: plan", unread: false, answer: null, holding: 0 };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    let rows = [plan];
    vi.spyOn(client, "visuals").mockImplementation(async () => rows);
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    fireEvent.click(await screen.findByTestId("visuals-button"));
    expect(screen.queryByTestId("visual-holding-v_plan")).toBeNull();
    expect(screen.queryByRole("img", { name: /^(holding|unread)$/ })).toBeNull();
    // The tasks queue on the engine; the event names only the caller, so the session reads its list again.
    rows = [{ ...plan, holding: 2 }];
    daemon.publish("task.queued", { repo_root: REPO, payload: { task_id: "t_1", caller_id: "sup1" } });
    expect(await screen.findByTestId("visual-holding-v_plan")).toBeTruthy();
    expect(screen.getByRole("img", { name: "holding" })).toBeTruthy();
    // The plan is decided while the stream is down: the missed events can't be replayed, so the daemon asks
    // for a resnapshot and no event names the change. The mounted entry still follows the list it reads.
    rows = [{ ...plan, holding: 0, answer: { option: "A", note: "", at: now } }];
    daemon.send({ type: "resnapshot", reason: "events_lost" });
    await waitFor(() => expect(screen.queryByTestId("visual-holding-v_plan")).toBeNull());
    expect(screen.queryByRole("img", { name: /^(holding|unread)$/ })).toBeNull();
  });

  it("visuals unread dot clears on view while Inbox removes notices and keeps unanswered prompts", async () => {
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now };
    const item: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "v_notice", reason: "visual is ready" };
    const prompt: InboxItemDTO = { ...item, visual_id: visual.id, reason: "asks you to choose" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [item, prompt] });
    const client = daemon.client();
    let rows = [{ ...visual, id: "v_notice", question: undefined, options: undefined }, visual, answered];
    vi.spyOn(client, "visuals").mockImplementation(async () => rows);
    vi.spyOn(client, "markVisualRead").mockImplementation(async (id) => {
      rows = rows.map((v) => v.id === id ? { ...v, unread: false } : v);
      const row = rows.find((v) => v.id === id)!;
      if (!row.options) daemon.data.inbox = daemon.data.inbox.filter((i) => i.visual_id !== id);
      daemon.publish("visual.read", { repo_root: REPO, root_id: row.session, payload: { visual: row.id } });
      return row;
    });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    const entry = await screen.findByTestId("visuals-button");
    expect(within(entry).getByLabelText("unread")).toBeTruthy();
    // The question counts, and so does the visual that only asks to be looked at.
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("2"));
    fireEvent.click(entry);
    fireEvent.click(screen.getByTestId("visual-row-v_notice"));
    await screen.findByTestId("visual-reader");
    await waitFor(() => expect(store.getState().inbox).toEqual([prompt]));
    expect(within(entry).getByLabelText("unread")).toBeTruthy();
    fireEvent.click(screen.getByTestId("visual-back"));
    expect(screen.getByTestId("inbox-badge").textContent).toBe("1");
    fireEvent.click(entry);
    fireEvent.click(screen.getByTestId(`visual-row-${visual.id}`));
    await screen.findByTestId("visual-reader");
    await waitFor(() => expect(within(entry).queryByLabelText("unread")).toBeNull());
    await act(async () => { await sync.idle(); });
    expect(store.getState().inbox).toEqual([prompt]);
    fireEvent.click(screen.getByTestId("visual-back"));
    expect(screen.getByTestId("inbox-badge").textContent).toBe("1");
    fireEvent.click(screen.getByTestId("inbox-link"));
    const cards = await screen.findAllByTestId("inbox-row");
    expect(cards).toHaveLength(1);
    expect(cards[0].dataset.kind).toBe("visual");
  });

  it("inbox drops a read visual without navigating", async () => {
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now };
    const notice: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: "v_notice", visual_rev: 1, reason: "visual is ready", detail: "Flow notice" };
    const prompt: InboxItemDTO = { ...notice, visual_id: visual.id, reason: "asks you to choose", detail: "Pick a flow" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [notice, prompt] });
    const { client, store, sync } = connectDaemon(daemon);
    // As brindle.visuals publishes them: the session's repo and root, the visual (and, on a read, whether
    // it still waits) in the payload. Elsewhere: another window or the CLI, nothing this app asked for.
    const engine = async (kind: string, id: string, pending?: boolean) => {
      if (!pending) daemon.data.inbox = daemon.data.inbox.filter((i) => i.visual_id !== id);
      await act(async () => { daemon.publish(kind, { repo_root: REPO, root_id: "sup1", payload: { visual: id, visual_rev: 1, ...(pending === undefined ? {} : { pending }) } }); });
    };
    const cards = () => screen.queryAllByTestId("inbox-row").map((c) => c.textContent?.includes("Flow notice") ? "notice" : "prompt").sort();
    const badge = () => screen.queryByTestId("inbox-badge")?.textContent ?? null;
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox" }} />);
    await waitFor(() => expect(cards()).toEqual(["notice", "prompt"]));
    await act(async () => sync.idle());
    expect(badge()).toBe("2");
    // A busy daemon: the inbox reads the events start don't answer until let go, oldest first.
    const reads: ((items: InboxItemDTO[]) => void)[] = [];
    const held = vi.spyOn(client, "inbox").mockImplementation(() => new Promise((resolve) => reads.push(resolve)));
    // Read, the question still waits for its answer; the read begun now still sees the notice.
    const before = daemon.data.inbox;
    await engine("visual.read", visual.id, true);
    expect(cards()).toEqual(["notice", "prompt"]);
    // The notice is read: gone at once, here and in the badge, with that read still out.
    await engine("visual.read", "v_notice", false);
    expect([cards(), badge()]).toEqual([["prompt"], "1"]);
    // The read from before it lands: it doesn't put the notice back.
    await act(async () => reads[0](before));
    expect([cards(), badge()]).toEqual([["prompt"], "1"]);
    await engine("visual.answered", visual.id);
    expect([cards(), badge()]).toEqual([[], null]);
    // The reads still out (one from before the answer) land, and the daemon answers again.
    held.mockRestore();
    await act(async () => { reads.slice(1).forEach((resolve, i) => resolve(i === 0 ? [prompt] : daemon.data.inbox)); });
    await act(async () => sync.idle());
    expect([cards(), badge()]).toEqual([[], null]);
  });

  it("opens from the header over the whole window with the sidebar hidden, and Esc or Back returns to the same sidebar and terminal", async () => {
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now - 600, goal: "Ship it" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root] });
    const client = daemon.client();
    // The engine's rows: marking read and keeping change them, as the daemon's store would.
    let rows = [visual, answered];
    const edit = (id: string, fields: Partial<VisualDTO>) => (rows = rows.map((v) => (v.id === id ? { ...v, ...fields } : v))).find((v) => v.id === id)!;
    vi.spyOn(client, "visuals").mockImplementation(async () => rows);
    const read = vi.spyOn(client, "markVisualRead").mockImplementation(async (id) => edit(id, { unread: false }));
    vi.spyOn(client, "keepVisual").mockImplementation(async (id) => edit(id, { kept: true }));
    const store = createAppStore();
    // The inbox as the engine has it: a blocked supervisor's question is one row, the same however often it asks.
    const supervisorAsks = { ...question, reason: "has a question", detail: null };
    const ask = (item: InboxItemDTO) => act(() => store.dispatch({ type: "snapshot", workspaces: store.getState().workspaces, inbox: [item] }));
    const needUser = (id: number, text: string) =>
      act(() => store.dispatch({ type: "stream", message: { type: "event", id, ts: now, kind: "autopilot.need_user", repo_root: REPO, root_id: "sup1", agent_id: "sup1", workspace_id: "proj", task_id: null, payload: { question: text } } }));
    const sync = startSync({ client, store, connect: daemon.connect });
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "session", root: "sup1", repo: REPO }} />);
    const terminal = await screen.findByTestId("terminal", {}, { timeout: 4000 });
    const sidebar = () => screen.getByRole("complementary", { name: "Sidebar" });
    const aside = sidebar();
    // The header uses an icon with an unread dot and an accessible Documents name.
    const entry = await screen.findByTestId("visuals-button");
    expect(entry.querySelector("svg")).toBeTruthy();
    expect(entry.textContent).toBe("");
    expect(entry.getAttribute("aria-label")).toBe("Documents");
    expect(entry.getAttribute("title")).toBe("Documents");
    expect(within(entry).getByLabelText("unread")).toBeTruthy();
    needUser(1, "Which database should the cache use?");
    ask(supervisorAsks);
    fireEvent.click(entry);
    const list = screen.getByTestId("visuals-panel");
    expect(within(list).queryByTestId("visual-row-v_old")).toBeNull();
    fireEvent.click(within(list).getByTestId("visuals-decided"));
    expect(within(list).getByTestId("visual-row-v_old")).toBeTruthy();
    fireEvent.click(within(list).getByTestId("visual-row-v_8f2c"));

    // The reader takes the window; the terminal still mounted under it, hidden; the sidebar and the session's bar out of sight.
    expect(screen.getByTestId("visual-reader")).toBeTruthy();
    // Browser development keeps the frame placeholder without calling the desktop shell.
    expect(screen.getByTestId("visual-frame").dataset.src).toBe("brindle-visual://v_8f2c/r2");
    expect(native.invoke).not.toHaveBeenCalled();
    expect(screen.getByTestId("chat-area").className).toContain("hidden");
    expect(screen.getByTestId("terminal")).toBe(terminal);
    expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
    expect(screen.queryByRole("button", { name: /Docs/ })).toBeNull();
    // Opening marks it read, though the header remains icon-only either way.
    await waitFor(() => expect(within(screen.getByTestId("visuals-button")).queryByLabelText("unread")).toBeNull());
    expect(screen.getByTestId("visuals-button").querySelector("svg")).toBeTruthy();
    expect(screen.getByTestId("visuals-button").textContent).toBe("");
    expect(read).toHaveBeenCalledTimes(1);
    expect(read).toHaveBeenCalledWith("v_8f2c", 2);
    // The ask there at opening badges nothing, read again or not; the supervisor asking anew (the same row) does.
    expect(screen.queryByRole("img", { name: "the agent asks something new" })).toBeNull();
    ask(supervisorAsks);
    expect(screen.queryByRole("img", { name: "the agent asks something new" })).toBeNull();
    needUser(2, "Should the cache be per user?");
    expect(screen.getByRole("img", { name: "the agent asks something new" })).toBeTruthy();
    // Keep: the engine's kept row shows at once.
    fireEvent.click(screen.getByTestId("visual-keep"));
    await waitFor(() => expect(screen.getByTestId("visual-keep").getAttribute("aria-pressed")).toBe("true"));

    // Esc: the chat back, the same terminal, the very sidebar it left (never unmounted, so as it was).
    act(() => void window.dispatchEvent(new KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true })));
    expect(screen.queryByTestId("visual-reader")).toBeNull();
    expect(screen.getByTestId("chat-area").className).not.toContain("hidden");
    expect(screen.getByTestId("terminal")).toBe(terminal);
    expect(sidebar()).toBe(aside);
    expect(within(sidebar()).getByTestId("tree-session-sup1")).toBeTruthy();

    // Opened again, the sidebar hides again.
    fireEvent.click(screen.getByTestId("visuals-button"));
    fireEvent.click(within(screen.getByTestId("visuals-panel")).getByTestId("visual-row-v_8f2c"));
    expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
    // A fresh open starts the badge over; another ask taking the open one's place (the same count) badges it.
    expect(screen.queryByRole("img", { name: "the agent asks something new" })).toBeNull();
    ask({ ...waiting, agent_id: "sup1", workspace_id: "proj" });
    expect(screen.getByRole("img", { name: "the agent asks something new" })).toBeTruthy();

    // Back, the button: the same sidebar and terminal again.
    vi.spyOn(client, "keptVisuals").mockResolvedValue([{ id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: REPO, answer: { option: "B", note: "", at: now }, kept_at: now }]);
    fireEvent.click(screen.getByTestId("visual-back"));
    expect(sidebar()).toBe(aside);
    expect(screen.getByTestId("terminal")).toBe(terminal);

    // Library › Kept docs: the kept copy opens in the same reader, read-only, on its own scheme path.
    fireEvent.click(within(sidebar()).getByRole("button", { name: /^Library/ }));
    fireEvent.click(await within(sidebar()).findByRole("button", { name: /^Kept docs/ }));
    fireEvent.click(await screen.findByTestId("kept-k_1"));
    const kept = screen.getByTestId("kept-reader");
    expect(within(kept).getByTestId("visual-frame").dataset.src).toBe("brindle-visual://kept/k_1");
    expect(within(kept).queryByTestId("visual-send")).toBeNull();
    // Esc closes the reader and stays in the Library; the next Esc, with nothing nested open, leaves it.
    fireEvent.keyDown(window, { key: "Escape" });
    expect(await screen.findByTestId("kept-k_1")).toBeTruthy();
    expect(screen.queryByTestId("kept-reader")).toBeNull();
    fireEvent.keyDown(window, { key: "Escape" });
    await waitFor(() => expect(screen.queryByTestId("kept-k_1")).toBeNull());
  });

  it.each(["Escape", "Back", "Answer", "Home"])("returns to the session from an Inbox visual after %s", async (leave) => {
    const session: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: now, goal: "Ship it" };
    const item: InboxItemDTO = { kind: "visual", agent_id: "sup1", root_id: "sup1", workspace_id: "proj", visual_id: visual.id, reason: "asks you to choose" };
    const daemon = new FakeDaemon({ repos: [{ repo_root: REPO, name: "proj" }], sessions: [session], workspaces: [root], inbox: [item] });
    const client = daemon.client();
    let row = visual;
    vi.spyOn(client, "visuals").mockImplementation(async () => [answered, row]);
    vi.spyOn(client, "markVisualRead").mockImplementation(async () => (row = { ...row, unread: false }));
    vi.spyOn(client, "answerVisual").mockImplementation(async (_id, _rev, option, note) => {
      row = { ...row, answer: { option: option ?? null, note, at: now } };
      daemon.data.inbox = [];
      daemon.publish("visual.answered", { root_id: "sup1" });
      return row;
    });
    const { store, sync } = connectDaemon(daemon, client);
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox", session: "sup1" }} />);
    const card = (await screen.findAllByTestId("inbox-row")).find((candidate) => candidate.dataset.kind === "visual")!;
    await waitFor(() => expect((within(card).getByRole("button", { name: "Open visual" }) as HTMLButtonElement).disabled).toBe(false));
    fireEvent.click(within(card).getByRole("button", { name: "Open visual" }));
    await waitFor(() => expect(screen.getByTestId("visual-frame").dataset.src).toBe("brindle-visual://v_8f2c/r2"));
    expect(screen.queryByRole("complementary", { name: "Sidebar" })).toBeNull();
    if (leave === "Answer") {
      fireEvent.click(screen.getByRole("radio", { name: "B · Gate on CI" }));
      fireEvent.click(screen.getByTestId("visual-send"));
      await waitFor(() => expect(store.getState().inbox).toEqual([]));
    }
    if (leave === "Home") {
      const home = screen.getByRole("button", { name: "Home" });
      expect(screen.getByTestId("visual-back").parentElement?.contains(home)).toBe(false);
      fireEvent.click(home);
      await screen.findByRole("region", { name: "New session" });
      expect(screen.queryByTestId("visual-reader")).toBeNull();
      return;
    }
    if (leave === "Escape") fireEvent.keyDown(window, { key: "Escape" });
    else if (leave === "Back") fireEvent.click(screen.getByTestId("visual-back"));
    expect((await screen.findByTestId("terminal")).textContent).toBe("sup1");
    expect(screen.getByTestId("chat-area").className).not.toContain("hidden");
    expect(screen.queryByTestId("inbox-session")).toBeNull();
    expect(screen.queryByTestId("visual-reader")).toBeNull();
    expect(screen.queryByTestId("inbox-row")).toBeNull();
  });

  it("stops asking when the prompt was answered in chat", () => {
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test" });
    const view = render(<VisualReader client={client} visual={{ ...visual, unread: false }} onBack={() => {}} onAnswered={() => {}} Frame={() => <div />} />);
    fireEvent.click(screen.getByRole("radio", { name: "B · Gate on CI" }));
    view.rerender(<VisualReader client={client} visual={{ ...visual, unread: false, answered_in_chat: true }} onBack={() => {}} onAnswered={() => {}} Frame={() => <div />} />);
    expect(screen.queryByRole("radiogroup")).toBeNull();
    expect(screen.queryByTestId("visual-send")).toBeNull();
    expect(screen.getByRole("status").getAttribute("data-state")).toBe("answered-in-chat");
    fireEvent.keyDown(window, { key: "b" });
    expect(screen.queryByRole("radio")).toBeNull();
  });

  it("sends a note-only answer from the free-text choice", async () => {
    let sent: unknown;
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url, init) => {
      if (String(url).endsWith("/answer")) sent = JSON.parse(init!.body as string);
      return new Response(JSON.stringify({ ...visual, answer: { option: null, note: "Stage it first", at: now } }));
    } });
    function Reader() {
      const [row, setRow] = useState(visual);
      return <VisualReader client={client} visual={row} onBack={() => {}} onAnswered={setRow} Frame={() => <div />} />;
    }
    render(<Reader />);
    fireEvent.click(screen.getByRole("radio", { name: "B · Gate on CI" }));
    fireEvent.click(screen.getByRole("radio", { name: "Something else…" }));
    const send = screen.getByTestId("visual-send") as HTMLButtonElement;
    expect(send.disabled).toBe(true);
    fireEvent.change(screen.getByRole("textbox", { name: "Your answer" }), { target: { value: "  Stage it first  " } });
    fireEvent.click(send);
    await screen.findByTestId("visual-answered");
    expect(sent).toEqual({ rev: 2, note: "Stage it first" });
    expect(screen.getByTestId("visual-answered").textContent).toContain("Stage it first");
  });

  it("selects the second visual option with 2 by position, ignores letters, and shows number hints", () => {
    // Labels and ids start with the opposite letter: shortcuts follow the displayed position.
    const reversed = { ...visual, options: [...visual.options!].reverse() };
    const { container } = render(<VisualReader client={new FakeDaemon().client()} visual={reversed} onBack={() => {}} onAnswered={() => {}} Frame={() => <div />} />);
    const options = screen.getAllByRole("radio");
    expect([...container.querySelectorAll("[role=radiogroup] kbd")].map((k) => k.textContent)).toEqual(["1", "2"]);
    fireEvent.keyDown(document.body, { key: "b" });
    expect(options[1].getAttribute("aria-checked")).toBe("false");
    fireEvent.keyDown(document.body, { key: "2" });
    expect(options[1].getAttribute("aria-checked")).toBe("true");
    expect(options[0].getAttribute("aria-checked")).toBe("false");
  });

  it("submits the selected visual option on Enter outside the note with no note", async () => {
    const sent: unknown[] = [];
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url, init) => {
      if (String(url).endsWith("/answer")) sent.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({ ...visual, answer: { option: "B", note: "", at: now } }));
    } });
    const onAnswered = vi.fn();
    render(<VisualReader client={client} visual={visual} onBack={() => {}} onAnswered={onAnswered} Frame={() => <div />} />);
    fireEvent.click(screen.getAllByRole("radio")[1]);
    await act(async () => { fireEvent.keyDown(document.body, { key: "Enter" }); });
    expect(sent).toEqual([{ rev: visual.rev, option: "B", note: "" }]);
    expect(onAnswered).toHaveBeenCalledOnce();
  });

  it("keeps the keyboard selection while typing b in the visual note", () => {
    render(<VisualReader client={new FakeDaemon().client()} visual={visual} onBack={() => {}} onAnswered={() => {}} Frame={() => <div />} />);
    const options = screen.getAllByRole("radio");
    fireEvent.keyDown(document.body, { key: "1" });
    expect(options[0].getAttribute("aria-checked")).toBe("true");
    const note = screen.getByRole("textbox");
    note.focus();
    fireEvent.keyDown(note, { key: "2" });
    fireEvent.change(note, { target: { value: "2" } });
    expect(note).toHaveProperty("value", "2");
    expect(options[0].getAttribute("aria-checked")).toBe("true");
    expect(options[1].getAttribute("aria-checked")).toBe("false");
  });

  it("submits the answer on Enter from the single-line note, the free-text box or a chosen option", async () => {
    const sent: unknown[] = [];
    const client = new DaemonClient({ baseUrl: "http://daemon/v1", token: "test", fetch: async (url, init) => {
      if (String(url).endsWith("/answer")) sent.push(JSON.parse(init!.body as string));
      return new Response(JSON.stringify({ ...visual, answer: { option: "B", note: "", at: now } }));
    } });
    function Reader() {
      const [row, setRow] = useState(visual);
      return <VisualReader client={client} visual={row} onBack={() => {}} onAnswered={setRow} Frame={() => <div />} />;
    }
    // A chosen option A with focus moved to an unchosen B: Enter leaves the answer to the native pick, so nothing is sent yet.
    render(<Reader />);
    fireEvent.click(screen.getByRole("radio", { name: "A · Tag first" }));
    const other = screen.getByRole("radio", { name: "B · Gate on CI" });
    other.focus();
    // fireEvent.keyDown returns false when the handler cancels the event; a browser then skips the native pick.
    expect(fireEvent.keyDown(other, { key: "Enter" })).toBe(true);
    fireEvent.click(other); // the native activation an uncanceled Enter produces on a focused radio
    expect(other.getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: "A · Tag first" }).getAttribute("aria-checked")).toBe("false");
    expect(sent).toEqual([]);
    cleanup();

    // A chosen option, Enter from its focused button with no note: exactly one answer, the option stays chosen.
    render(<Reader />);
    const option = screen.getByRole("radio", { name: "B · Gate on CI" });
    fireEvent.click(option);
    option.focus();
    fireEvent.keyDown(option, { key: "Enter" });
    await screen.findByTestId("visual-answered");
    expect(sent).toEqual([{ rev: 2, option: "B", note: "" }]);
    cleanup();

    sent.length = 0;
    render(<Reader />);
    fireEvent.click(screen.getByRole("radio", { name: "B · Gate on CI" }));
    const note = screen.getByRole("textbox", { name: "Add a note" });
    expect(note).toBeInstanceOf(HTMLInputElement);
    fireEvent.change(note, { target: { value: "Line one\nLine two" } });
    expect((note as HTMLInputElement).value).toBe("Line oneLine two");
    fireEvent.keyDown(note, { key: "Enter", shiftKey: true });
    fireEvent.keyDown(note, { key: "Enter", isComposing: true });
    expect(sent).toEqual([]);
    fireEvent.keyDown(note, { key: "Enter" });
    await waitFor(() => expect(sent).toEqual([{ rev: 2, option: "B", note: "Line oneLine two" }]));
    cleanup();

    // Enter from the free-text box with no option chosen sends nothing.
    sent.length = 0;
    render(<Reader />);
    fireEvent.click(screen.getByRole("radio", { name: "Something else…" }));
    const own = screen.getByRole("textbox", { name: "Your answer" });
    fireEvent.keyDown(own, { key: "Enter" });
    expect(sent).toEqual([]);
    fireEvent.change(own, { target: { value: "Stage it" } });
    fireEvent.keyDown(own, { key: "Enter" });
    await waitFor(() => expect(sent).toEqual([{ rev: 2, option: undefined, note: "Stage it" }]));
  });

  describe.each(["answerVisual", "keepVisual"] as const)("%s", (action) => {
    it.each([null, { ...visual, id: "v_other" }, { ...visual, rev: 3 }])("ignores a pending response after replacing its reader with %j", async (replacement) => {
      let resolve!: (row: VisualDTO) => void;
      const client = new FakeDaemon().client();
      vi.spyOn(client, action).mockImplementation(() => new Promise<VisualDTO>((done) => { resolve = done; }));
      const onAnswered = vi.fn();
      const reader = (row: VisualDTO) => <VisualReader client={client} visual={row} onAnswered={onAnswered} onBack={() => view.rerender(<div>Old session</div>)} Frame={() => <div />} />;
      const view = render(reader(visual));
      if (action === "answerVisual") fireEvent.click(screen.getByRole("radio", { name: "B · Gate on CI" }));
      fireEvent.click(screen.getByTestId(action === "answerVisual" ? "visual-send" : "visual-keep"));
      view.rerender(replacement ? reader(replacement) : <div>Another session</div>);
      await act(async () => resolve(action === "answerVisual" ? { ...visual, answer: { option: "B", note: "", at: now } } : { ...visual, kept: true }));
      expect(replacement ? screen.getByTestId("visual-reader") : screen.getByText("Another session")).toBeTruthy();
      expect(onAnswered).not.toHaveBeenCalled();
      if (replacement && action === "keepVisual") expect(screen.getByTestId("visual-keep")).toHaveProperty("disabled", false);
    });
  });

  it("can dismiss a visual prompt without answering, closing the reader like Back", async () => {
    const sup: SessionDTO = { id: "sup1", workspace_id: "proj", profile: "supervisor", status: "idle", mode: "interactive", created_at: 0, goal: "Ship" };
    const daemon = new FakeDaemon({
      repos: [{ repo_root: REPO, name: "proj" }], sessions: [sup], workspaces: [root],
      inbox: [{ kind: "visual", agent_id: "sup1", root_id: visual.session, workspace_id: "proj", visual_id: visual.id, reason: "asks you to choose", detail: visual.title }],
    });
    daemon.visualRows = [visual];
    const client = daemon.client();
    const store = createAppStore();
    const sync = startSync({ client, store, repo: REPO, connect: daemon.connect });
    const answer = vi.spyOn(client, "answerVisual");
    renderApp(<App store={store} client={client} refresh={sync.refresh} initialRoute={{ screen: "inbox", session: "sup1" }} />);
    const card = (await screen.findAllByTestId("inbox-row")).find((candidate) => candidate.dataset.kind === "visual")!;
    await waitFor(() => expect((within(card).getByRole("button", { name: "Open visual" }) as HTMLButtonElement).disabled).toBe(false));
    await waitFor(() => expect(screen.getByTestId("inbox-badge").textContent).toBe("1"));
    fireEvent.click(within(card).getByRole("button", { name: "Open visual" }));
    fireEvent.click(await screen.findByTestId("visual-dismiss"));
    // Back to the session, as Back does; the Inbox count and card clear, the visual stays in the session.
    expect((await screen.findByTestId("terminal")).textContent).toBe("sup1");
    expect(screen.queryByTestId("visual-reader")).toBeNull();
    await waitFor(() => expect(screen.queryByTestId("inbox-badge")).toBeNull());
    fireEvent.click(screen.getByTestId("inbox-link"));
    await screen.findByRole("region", { name: "Inbox" });
    expect(screen.queryByTestId("inbox-row")).toBeNull();
    expect(daemon.visualDismissals).toEqual([{ id: visual.id, rev: visual.rev }]);
    expect((await client.visuals(visual.session)).map((v) => v.id)).toEqual([visual.id]);
    expect(answer).not.toHaveBeenCalled();
  });

  const takesFiles: VisualDTO = { ...visual, answer_agent_id: "a_sup", accepts_files: true };
  it("shows attach controls only when the provider accepts files, and sends uploaded paths after the uploads finish", async () => {
    const client = new FakeDaemon().client();
    let finish!: (r: { paths: string[]; text: string }) => void;
    const attach = vi.spyOn(client, "attach").mockImplementation(() => new Promise((done) => { finish = done; }));
    const answer = vi.spyOn(client, "answerVisual").mockResolvedValue({ ...takesFiles, answer: { option: "A", note: "", at: now, attachments: ["/up/a.png"] } });
    const view = render(<VisualReader client={client} visual={visual} onAnswered={() => {}} onBack={() => {}} Frame={() => <div />} />);
    expect(screen.queryByRole("button", { name: "Attach" })).toBeNull();
    view.rerender(<VisualReader client={client} visual={takesFiles} onAnswered={() => {}} onBack={() => {}} Frame={() => <div />} />);
    fireEvent.click(screen.getByRole("radio", { name: "A · Tag first" }));
    // Enter on Attach opens the picker; it doesn't submit the answer.
    expect(fireEvent.keyDown(screen.getByRole("button", { name: "Attach" }), { key: "Enter" })).toBe(true);
    expect(answer).not.toHaveBeenCalled();
    fireEvent.change(screen.getByTestId("visual-attach-input"), { target: { files: [new File(["x"], "a.png", { type: "image/png" })] } });
    await waitFor(() => expect(attach).toHaveBeenCalledWith("a_sup", { name: "a.png", data_base64: "eA==" }));
    expect((screen.getByTestId("visual-send") as HTMLButtonElement).disabled).toBe(true);
    await act(async () => finish({ paths: ["/up/a.png"], text: "" }));
    const send = screen.getByTestId("visual-send") as HTMLButtonElement;
    expect(send.disabled).toBe(false);
    fireEvent.click(send);
    await waitFor(() => expect(answer).toHaveBeenCalledWith(visual.id, visual.rev, "A", "", ["/up/a.png"]));
    view.rerender(<VisualReader client={client} visual={{ ...takesFiles, answer: { option: "A", note: "", at: now, attachments: ["/up/a.png"] } }} onAnswered={() => {}} onBack={() => {}} Frame={() => <div />} />);
    expect(screen.getByTestId("visual-answered").textContent).toContain("attached a.png");
  });

  it("attach: a copied file with filename text and drops upload, chips are removable, failures show, and a stale upload is dropped", async () => {
    const client = new FakeDaemon().client();
    const finish: ((r: { paths: string[]; text: string }) => void)[] = [];
    const attach = vi.spyOn(client, "attach").mockImplementation(() => new Promise((done) => { finish.push(done); }));
    const reader = (row: VisualDTO) => <VisualReader client={client} visual={row} onAnswered={() => {}} onBack={() => {}} Frame={() => <div />} />;
    const view = render(reader(takesFiles));
    Object.defineProperty(document, "elementFromPoint", { configurable: true, value: (x: number) => x < 100 ? screen.getByTestId("visual-answer") : document.body });
    // A drop elsewhere is ignored; one over the bar uploads what it carried.
    await act(async () => drops.handle({ type: "drop", x: 500, y: 1, read: async () => [{ path: "/elsewhere" }] }));
    expect(attach).not.toHaveBeenCalled();
    await act(async () => drops.handle({ type: "drop", x: 5, y: 1, read: async () => [{ path: "/Users/me/notes.txt" }] }));
    expect(attach).toHaveBeenCalledWith("a_sup", { path: "/Users/me/notes.txt" });
    await act(async () => finish[0]({ paths: ["/up/notes.txt"], text: "" }));
    fireEvent.click(screen.getByRole("button", { name: "Remove notes.txt" }));
    expect(screen.queryByText("notes.txt")).toBeNull();
    // A paste with files uploads them and is kept out of the note.
    fireEvent.paste(screen.getByLabelText("Add a note"), { clipboardData: { files: [new File(["y"], "shot.png")] } });
    await waitFor(() => expect(attach).toHaveBeenCalledTimes(2));
    await act(async () => finish[1]({ paths: ["/up/shot.png"], text: "" }));
    expect(screen.getByText("shot.png")).toBeTruthy();
    attach.mockRejectedValueOnce(new Error("too big"));
    await act(async () => drops.handle({ type: "drop", x: 5, y: 1, read: async () => [{ path: "/big" }] }));
    expect(screen.getByRole("alert").textContent).toContain("too big");
    // Text suppresses image bytes; Finder's filename text still allows native files, across revision changes.
    native.enabled = true;
    await act(async () => { fireEvent.paste(screen.getByLabelText("Add a note"), { clipboardData: { files: [new File(["z"], "image.png", { type: "image/png" })], getData: () => "plain" } }); });
    expect((screen.getByLabelText("Add a note") as HTMLInputElement).value).toBe("plain");
    expect(attach).toHaveBeenCalledTimes(3);
    const note = screen.getByLabelText("Add a note") as HTMLInputElement;
    fireEvent.change(note, { target: { value: "" } });
    const reads: ((files: unknown[]) => void)[] = [];
    drops.clipboard = () => new Promise(done => reads.push(done));
    fireEvent.paste(note, { clipboardData: { files: [], getData: () => "pasted" } });
    fireEvent.change(note, { target: { value: `${note.value}x` } });
    note.setSelectionRange(note.value.length, note.value.length);
    fireEvent.paste(note, { clipboardData: { files: [], getData: () => "two" } });
    await act(async () => reads[1]([]));
    await act(async () => reads[0]([]));
    const ordered = note.value;
    drops.clipboard = () => Promise.reject(new Error("clipboard unavailable"));
    note.setSelectionRange(note.value.length, note.value.length);
    await act(async () => { fireEvent.paste(note, { clipboardData: { files: [], getData: () => "fallback" } }); });
    expect([ordered, note.value]).toEqual(["pastedxtwo", "pastedxtwofallback"]);
    expect(screen.getByRole("alert").textContent).toContain("clipboard unavailable");
    fireEvent.change(note, { target: { value: "" } });
    let clip!: (files: unknown[]) => void;
    drops.clipboard = () => new Promise((done) => { clip = done; });
    fireEvent.click(screen.getAllByRole("radio")[0]);
    const send = screen.getByTestId("visual-send") as HTMLButtonElement;
    expect(send.disabled).toBe(false);
    fireEvent.paste(screen.getByLabelText("Add a note"), { clipboardData: { files: [], getData: () => "old.png" } });
    expect(send.disabled).toBe(true);
    view.rerender(reader({ ...takesFiles, rev: 3 }));
    await act(async () => clip([{ path: "/clip/old.png" }]));
    expect(attach).toHaveBeenCalledTimes(3);
    const revisedNote = screen.getByLabelText("Add a note") as HTMLInputElement;
    fireEvent.change(revisedNote, { target: { value: "keep" } });
    revisedNote.setSelectionRange(1, 3);
    fireEvent.paste(revisedNote, { clipboardData: { files: [], getData: () => "new.png" } });
    fireEvent.change(revisedNote, { target: { value: `${revisedNote.value}x` } });
    await act(async () => clip([{ path: "/clip/new.png" }]));
    await waitFor(() => expect(attach).toHaveBeenLastCalledWith("a_sup", { path: "/clip/new.png" }));
    expect(revisedNote.value).toBe("keepx");
    // A result that lands after the revision changed is dropped.
    await act(async () => drops.handle({ type: "drop", x: 5, y: 1, read: async () => [{ path: "/late" }] }));
    view.rerender(reader({ ...takesFiles, rev: 4 }));
    await act(async () => finish[3]({ paths: ["/up/late.txt"], text: "" }));
    expect(screen.queryByText("late.txt")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
    const currentNote = screen.getByLabelText("Add a note") as HTMLInputElement;
    drops.clipboard = () => Promise.resolve([]);
    await act(async () => { fireEvent.paste(currentNote, { clipboardData: { files: [], getData: () => "a\r\nb" } }); });
    currentNote.setSelectionRange(currentNote.value.length, currentNote.value.length);
    await act(async () => { fireEvent.paste(currentNote, { clipboardData: { files: [], getData: () => "x" } }); });
    const outcomes = [currentNote.value];
    attach.mockResolvedValue({ paths: [], text: "" });
    for (const [end, order, secondFile] of [[null, [0, 1], true], [null, [1, 0], true], [3, [0, 1], true], [3, [1, 0], true], [3, [0, 1], false], [3, [1, 0], false]] as const) {
      fireEvent.change(currentNote, { target: { value: "keep" } });
      const pending: ((files: unknown[]) => void)[] = [];
      drops.clipboard = () => new Promise(done => pending.push(done));
      for (const name of ["one.png", secondFile ? "two.png" : "two"]) {
        currentNote.setSelectionRange(0, name === "one.png" ? currentNote.value.length : end ?? currentNote.value.length);
        fireEvent.paste(currentNote, { clipboardData: { files: [], getData: () => name } });
      }
      for (const index of order) await act(async () => pending[index](index && !secondFile ? [] : [{ path: index ? "/two.png" : "/one.png" }]));
      outcomes.push(currentNote.value);
    }
    expect(outcomes).toEqual(["abx", "keep", "keep", "keep", "keep", "two", "two"]);
  });

  const open: VisualSource = { kind: "session", id: visual.id, rev: visual.rev };
  it.each([
    ["another visual's choice", { ...open, id: "v_other" }, { type: "choice", option: "B" }, { picked: false, back: false }],
    ["an older revision's choice", { ...open, rev: 1 }, { type: "choice", option: "B" }, { picked: false, back: false }],
    ["an option the tool call didn't give", open, { type: "choice", option: "Z" }, { picked: false, back: false }],
    ["the open visual's Esc", open, { type: "brindle.esc" }, { picked: false, back: true }],
    ["the open visual's choice, sent", open, { type: "choice", option: "B" }, { picked: true, back: false }],
  ] as const)("%s", async (_name, from, data, want) => {
    let post: VisualFrameProps["onMessage"] = () => undefined;
    const Frame = ({ onMessage }: VisualFrameProps) => ((post = onMessage), <div data-testid="visual-frame" />);
    const sent: { rev: number; option: string | undefined; note: string }[] = [];
    // The engine's rows, and list reads it can hold: each answers with the rows as they were when asked.
    let rows: VisualDTO[] = [{ ...visual, unread: false }];
    let hold = false;
    const held: (() => void)[] = [];
    const fake: VisualsClient & Pick<DaemonClient, "visualPage"> = {
      dismissVisual: async () => visual,
      visualPage: vi.fn(),
      visuals: () => {
        const asked = rows;
        return new Promise((ok) => (hold ? held.push(() => ok(asked)) : ok(asked)));
      },
      answerVisual: async (_id, rev, option, note) => {
        sent.push({ rev, option, note });
        rows = rows.map((v) => ({ ...v, answer: { option: option ?? null, note, at: now } }));
        return rows[0];
      },
      keepVisual: async () => rows[0],
      unkeepVisual: async () => rows[0],
      markVisualRead: async () => ({}),
    };
    const back = vi.fn();
    const store = createAppStore();
    function Reader() {
      const { visuals, put, read } = useVisuals(fake, visual.session);
      return <VisualReader client={fake} visual={visuals?.find((v) => v.id === visual.id) ?? null} loading={visuals === null} onBack={back} onAnswered={put} onRead={read} Frame={Frame} />;
    }
    render(
      inTestStore(<><Reader /></>, store),
    );
    await screen.findByTestId("visual-frame");
    act(() => post(data, from));
    expect(back).toHaveBeenCalledTimes(want.back ? 1 : 0);
    const send = screen.getByTestId("visual-send") as HTMLButtonElement;
    expect(screen.getByRole("radio", { name: "B · Gate on CI" }).getAttribute("aria-checked")).toBe(String(want.picked));
    expect(send.disabled).toBe(!want.picked);
    if (!want.picked) return;
    const option = screen.getByRole("radio", { name: "B · Gate on CI" });
    fireEvent.click(option);
    expect(option.getAttribute("aria-checked")).toBe("false");
    expect(send.disabled).toBe(true);
    fireEvent.click(option);
    // A list read begun on the bus before the answer, still out when the answer lands.
    hold = true;
    await act(async () => store.dispatch({ type: "stream", message: { type: "event", id: 1, ts: now, kind: "visual.published", repo_root: null, root_id: visual.session, agent_id: null, workspace_id: null, task_id: null, payload: {} } }));
    expect(held).toHaveLength(1);
    // Only the bar's Send answers, for the revision on screen.
    fireEvent.change(screen.getByLabelText("Add a note"), { target: { value: "ship it" } });
    fireEvent.click(send);
    await waitFor(() => expect(screen.getByTestId("visual-answered").textContent).toContain("B · Gate on CI"));
    expect(sent).toEqual([{ rev: 2, option: "B", note: "ship it" }]);
    // Keep the follow-up out while the older read returns, so it can't mask a stale answer bar.
    await act(async () => held.shift()!());
    expect(screen.getByTestId("visual-answered")).toBeTruthy();
    expect(screen.queryByTestId("visual-send")).toBeNull();
    await act(async () => held.shift()!());
  });

  it("never commits the previous plan while opening another Library document", async () => {
    const a: Plan = {
      id: "v_a", session: "sup1", title: "A", rev: 1, state: "open", markdown: "A", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [{ id: "only-a", title: "A section", markdown: "A content" }],
    };
    const b: Plan = { ...a, id: "v_b", title: "B", sections: [{ id: "only-b", title: "B section", markdown: "B content" }] };
    const row = (plan: Plan): VisualDTO => ({ ...visual, id: plan.id, kind: "plan", title: plan.title, unread: false });
    const client = new FakeDaemon().client();
    let identify!: (v: VisualDTO) => void;
    let read!: (p: Plan) => void;
    vi.spyOn(client, "libraryDesignPlan").mockImplementation((id) => id === "doc_a" ? Promise.resolve(row(a)) : new Promise((resolve) => { identify = resolve; }));
    vi.spyOn(client, "plan").mockImplementation((id) => id === a.id ? Promise.resolve(a) : new Promise((resolve) => { read = resolve; }));
    vi.spyOn(client, "designWorkItems").mockResolvedValue({ items: [], epic: null, connected: {}, done: 0, total: 0 });
    // Inspect every commit: an effect can clear the wrong doc before rerender() returns,
    // hiding the flash from an assertion on only the final DOM.
    const commits: { id: string; old: boolean; current: boolean }[] = [];
    const reader = (id: string) => <Profiler id={id} onRender={(selected) => commits.push({
      id: selected,
      old: !!document.querySelector("#plan-only-a"),
      current: !!document.querySelector("#plan-only-b"),
    })}><LibraryDesign client={client} docId={id} onBack={() => {}} /></Profiler>;
    const view = render(reader("doc_a"));
    await act(async () => {});
    expect(document.querySelector("#plan-only-a")).not.toBeNull();
    view.rerender(reader("doc_b"));
    expect(screen.queryByTestId("plan-doc")).toBeNull();
    expect(screen.getByRole("status")).toBeTruthy();
    await act(async () => identify(row(b)));
    expect(screen.queryByTestId("plan-doc")).toBeNull();
    await act(async () => read(b));
    expect(document.querySelector("#plan-only-b")).not.toBeNull();
    const openingB = commits.filter((commit) => commit.id === "doc_b");
    expect(openingB.length).toBeGreaterThan(0);
    expect(openingB.every((commit) => !commit.old)).toBe(true);
    expect(openingB.at(-1)?.current).toBe(true);
  });

  it("opens a question reply, returns to the Library plan and follows a cross-session linked visual", async () => {
    const uri = `brindle://visual/${visual.id}`;
    const other = { ...visual, id: "v_bba9e6f85852", session: "sup2", kept: true, unread: false };
    const plan: Plan = {
      id: "v_plan", session: visual.session, title: "Plan", rev: 1, state: "open", markdown: "Plan",
      created_at: now, queued: 0, lede: "", split: [], decisions: [],
      sections: [{ id: "summary", title: "Summary", markdown: `See [the design](brindle://visual/${other.id}).` }],
      threads: [{ id: 1, rev: 1, author: "person", at: now, text: "@brindle show me the visual", kind: "comment",
        question: true, status: "open", anchor: { kind: "section", section: "summary", state: "current" },
        replies: [{ id: 2, author: "supervisor", from_supervisor: true, at: now, text: uri }] }],
    };
    const daemon = new FakeDaemon();
    const fetch = daemon.fetch;
    daemon.fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : input.toString());
      if (url.pathname === `/v1/visuals/${other.id}/linked` && url.searchParams.get("session") === plan.session) {
        return Promise.resolve(Response.json(other));
      }
      return fetch(input, init);
    };
    const client = daemon.client();
    vi.spyOn(client, "libraryDesignPlan").mockResolvedValue({ ...visual, id: plan.id, kind: "plan", unread: false });
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "visuals").mockResolvedValue([{ ...visual, unread: false }]);
    vi.spyOn(client, "designWorkItems").mockResolvedValue({ items: [], epic: null, connected: {}, done: 0, total: 0 });
    render(<LibraryDesign client={client} docId="doc_a" onBack={() => {}} />);
    const reply = await within(await screen.findByTestId("thread-1")).findByRole("link");
    fireEvent.click(reply);
    const reader = await screen.findByTestId("visual-reader");
    expect((await within(reader).findByTestId("visual-frame")).getAttribute("data-src")).toContain(visual.id);
    fireEvent.click(within(reader).getByTestId("visual-back"));
    expect(await screen.findByTestId("thread-1")).toBeTruthy();
    fireEvent.click(await screen.findByRole("link", { name: "the design" }));
    expect((await screen.findByTestId("visual-frame")).getAttribute("data-src")).toContain(other.id);
  });

  it("the author's approved plan offers one Build: the ownership strip's, on a daemon with the routes", async () => {
    const plan: Plan = atPhase({ id: "v_own", session: "sup1", title: "Owned", rev: 3, state: "open", markdown: "Owned", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [] }, "approved");
    const block = (build: boolean) => ({ author: { id: "u_maya", name: "Maya" }, owner: { id: "u_maya", name: "Maya", member: true, since: 1 }, assigned: null, build: null,
      last_release: null, awaiting_owner_sync: false, can: { take: false, assign: true, build, release: true, admin_release: false } });
    const open = async (api: string, ownership = block(true)) => {
      const client = new FakeDaemon().client();
      vi.spyOn(client, "libraryDesignPlan").mockResolvedValue({ ...visual, id: plan.id, kind: "plan", title: plan.title, unread: false });
      vi.spyOn(client, "plan").mockResolvedValue(plan);
      vi.spyOn(client, "designWorkItems").mockResolvedValue({ items: [], epic: null, connected: {}, done: 0, total: 0 });
      vi.spyOn(client, "meta").mockResolvedValue({ api_version: api } as Awaited<ReturnType<DaemonClient["meta"]>>);
      vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "u_maya", org_id: "org_1" } as Awaited<ReturnType<DaemonClient["account"]>>);
      vi.spyOn(client, "doc").mockResolvedValue({ id: "doc_own", title: "Owned", updated_at: 1, files: [], mentions: [], shared_with: [],
        design: { rev: 3, ready: true, sign_offs: [{ sub: "u_sam", rev: 3 }], ownership } } as unknown as Awaited<ReturnType<DaemonClient["doc"]>>);
      render(<LibraryDesign client={client} docId="doc_own" onBack={() => {}} />);
      await waitFor(() => expect(screen.getByTestId("plan-doc")).toBeTruthy());
    };
    await open("1.1");
    await waitFor(() => expect(screen.getByTestId("plan-ownership").querySelector('[data-action="build"]')).not.toBeNull());
    expect(screen.queryByTestId("plan-build")).toBeNull();
    cleanup();

    await open("1.0");
    await waitFor(() => expect(screen.getByTestId("plan-build")).toBeTruthy());
    expect(screen.queryByTestId("plan-ownership")).toBeNull();
    cleanup();

    // A strip that offers no Build (the server's setting off: can all false) leaves the reader's own.
    await open("1.1", block(false));
    await waitFor(() => expect(screen.getByTestId("plan-ownership")).toBeTruthy());
    expect(screen.getByTestId("plan-ownership").querySelector('[data-action="build"]')).toBeNull();
    expect(screen.getByTestId("plan-build")).toBeTruthy();
  });

  const SHIP_CONTROLS = [
    ["approved, and the Library offers the mark", "approved", { move: ["shipped"] }, ["move-shipped"]],
    ["approved, and shared with a team from the Library", "approved", { move: [], team: true }, []],
    ["marked shipped here only", "shipped", { move: ["shipped"] }, ["plan-move-back"]],
    ["marked shipped here and on the Library", "shipped", { move: ["approved"], moved: true }, ["move-approved"]],
    ["being updated by its session", "paused", { move: ["shipped"] }, []],
    ["approved, and the Library offers a mark on an older version", "approved", { move: ["shipped"], behind: true }, ["plan-mark-shipped"]],
  ] as const;
  it.each([
    ...SHIP_CONTROLS.map((row) => ["Library", ...row] as const),
    // The session's reader has its own wiring: the Library offers a mark, has one, or would refuse it.
    ...[0, 3, 5].map((i) => ["session", ...SHIP_CONTROLS[i]!] as const),
    ["draft row", ...SHIP_CONTROLS[0]] as const,    // it asks the Library about the copy too
  ])("a never-shared plan's Library copy, opened from the %s, has one shipped control: %s", async (from, _case, phase, library: { move: readonly string[]; moved?: boolean; team?: boolean; behind?: boolean }, controls) => {
    const maya = { id: "u_maya", name: "Maya" };
    const plan: Plan = atPhase({ id: "v_own", session: "sup1", title: "Owned", rev: 3, state: "approved", markdown: "Owned", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [], library_doc: "doc_own", library_rev: library.behind ? 2 : 3 }, phase);
    const mine = { kind: "user", id: "u_maya" };
    const client = new FakeDaemon().client();
    const row: VisualDTO = { ...visual, id: plan.id, kind: "plan", title: plan.title, unread: false };
    vi.spyOn(client, "libraryDesignPlan").mockResolvedValue(row);
    vi.spyOn(client, "visuals").mockResolvedValue([row]);
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "designWorkItems").mockResolvedValue({ items: [], epic: null, connected: {}, done: 0, total: 0 });
    vi.spyOn(client, "meta").mockResolvedValue({ api_version: "1.1" } as Awaited<ReturnType<DaemonClient["meta"]>>);
    vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "u_maya", org_id: "org_1" } as Awaited<ReturnType<DaemonClient["account"]>>);
    vi.spyOn(client, "doc").mockResolvedValue({ id: "doc_own", title: "Owned", updated_at: 1, files: [], mentions: [],
      scope: mine, shared_with: library.team ? [{ kind: "group", id: "g1" }] : [],
      design: { rev: 3, ready: true, sign_offs: [{ sub: "u_sam", rev: 3 }], ownership: { author: maya, owner: { ...maya, member: true, since: 1 }, assigned: null, build: null,
        last_release: null, awaiting_owner_sync: false, moved: library.moved ? { stage: "shipped", by: maya, at: 2 } : null,
        can: { take: false, assign: true, build: false, release: true, admin_release: false, move: library.move } } } } as unknown as Awaited<ReturnType<DaemonClient["doc"]>>);
    render(from === "Library" ? <LibraryDesign client={client} docId="doc_own" onBack={() => {}} />
      : from === "draft row" ? <LibraryDesign client={client} docId={plan.id} draft={{ repo: REPO, session: plan.session }} onBack={() => {}} />
      : <VisualReader client={client} visual={{ ...visual, id: plan.id, kind: "plan", title: plan.title }} onBack={() => {}} onAnswered={() => {}} />);
    await screen.findByTestId("plan-doc");
    await waitFor(() => expect(client.doc).toHaveBeenCalled());
    await act(async () => {});
    const shown = () => [...document.querySelectorAll<HTMLElement>("[data-testid=plan-mark-shipped], [data-testid=plan-move-back], [data-action^=move-]")]
      .map((b) => b.dataset.action ?? b.dataset.testid);
    await waitFor(() => expect(shown()).toEqual(controls));
  });

  it("makes no new shipped mark here once the Library's copy can't be read again", async () => {
    const maya = { id: "u_maya", name: "Maya" };
    const plan: Plan = atPhase({ id: "v_own", session: "sup1", title: "Owned", rev: 3, state: "approved", markdown: "Owned", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [], library_doc: "doc_own", library_rev: 3 }, "approved");
    const client = new FakeDaemon().client();
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "meta").mockResolvedValue({ api_version: "1.1" } as Awaited<ReturnType<DaemonClient["meta"]>>);
    vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "u_maya", org_id: "org_1" } as Awaited<ReturnType<DaemonClient["account"]>>);
    const doc = vi.spyOn(client, "doc").mockResolvedValue({ id: "doc_own", title: "Owned", updated_at: 1, files: [], mentions: [], shared_with: [],
      design: { rev: 3, ready: true, sign_offs: [], ownership: { author: maya, owner: { ...maya, member: true, since: 1 }, assigned: null, build: null,
        last_release: null, awaiting_owner_sync: false, moved: null,
        can: { take: false, assign: true, build: false, release: true, admin_release: false, move: [] } } } } as unknown as Awaited<ReturnType<DaemonClient["doc"]>>);
    render(<VisualReader client={client} visual={{ ...visual, id: plan.id, kind: "plan", title: plan.title }} onBack={() => {}} onAnswered={() => {}} />);
    await screen.findByTestId("plan-mark-shipped");

    doc.mockRejectedValue(new DaemonError("unavailable", "offline", 503));    // it may have been shared since
    act(() => libraryChanged());
    await waitFor(() => expect(screen.queryByTestId("plan-mark-shipped")).toBeNull());
    await act(async () => {});
    expect(screen.queryByTestId("plan-mark-shipped")).toBeNull();

    doc.mockRejectedValue(Object.assign(new DaemonError("not_entitled", "sign in", 402), { signIn: true }));    // still not known
    act(() => libraryChanged());
    await act(async () => {});
    expect(screen.queryByTestId("plan-mark-shipped")).toBeNull();

    doc.mockRejectedValue(new DaemonError("not_found", "deleted", 404));    // no copy left: this Mac's mark is the only one
    act(() => libraryChanged());
    await screen.findByTestId("plan-mark-shipped");
  });

  it("keeps the Library's Mark shipped off what the reader last read once it can't be read again", async () => {
    const maya = { id: "u_maya", name: "Maya" };
    const plan: Plan = atPhase({ id: "v_own", session: "sup1", title: "Owned", rev: 3, state: "approved", markdown: "Owned", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [], library_doc: "doc_own", library_rev: 3 }, "approved");
    const client = new FakeDaemon().client();
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "meta").mockResolvedValue({ api_version: "1.1" } as Awaited<ReturnType<DaemonClient["meta"]>>);
    vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "u_maya", org_id: "org_1" } as Awaited<ReturnType<DaemonClient["account"]>>);
    const doc = vi.spyOn(client, "doc").mockResolvedValue({ id: "doc_own", title: "Owned", updated_at: 1, files: [], mentions: [], shared_with: [],
      design: { rev: 3, ready: true, sign_offs: [], ownership: { author: maya, owner: { ...maya, member: true, since: 1 }, assigned: null, build: null,
        last_release: null, awaiting_owner_sync: false, moved: null,
        can: { take: false, assign: true, build: false, release: true, admin_release: false, move: ["shipped"] } } } } as unknown as Awaited<ReturnType<DaemonClient["doc"]>>);
    render(<VisualReader client={client} visual={{ ...visual, id: plan.id, kind: "plan", title: plan.title }} onBack={() => {}} onAnswered={() => {}} />);
    const offered = () => !!document.querySelector("[data-action=move-shipped]:not(:disabled)");
    await waitFor(() => expect(offered()).toBe(true));

    doc.mockRejectedValue(new DaemonError("unavailable", "offline", 503));
    act(() => libraryChanged());
    await act(async () => {});
    expect(offered()).toBe(false);
  });

  it("an archived version of the author's shipped plan says who has it and offers no action on the live plan", async () => {
    const plan: Plan = atPhase({ id: "v_own", session: "sup1", title: "Owned", rev: 3, state: "approved", markdown: "Owned", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [] }, "shipped");
    const ownership = { author: { id: "u_maya", name: "Maya" }, owner: { id: "u_maya", name: "Maya", member: true, since: 1 }, assigned: null, build: null,
      last_release: null, awaiting_owner_sync: false, moved: { stage: "shipped", by: { id: "u_maya", name: "Maya" }, at: 2 },
      can: { take: false, assign: true, build: false, release: true, admin_release: false, move: ["approved"] } };
    const client = new FakeDaemon().client();
    vi.spyOn(client, "libraryDesignPlan").mockResolvedValue({ ...visual, id: plan.id, kind: "plan", title: plan.title, unread: false });
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    vi.spyOn(client, "designWorkItems").mockResolvedValue({ items: [], epic: null, connected: {}, done: 0, total: 0 });
    vi.spyOn(client, "meta").mockResolvedValue({ api_version: "1.1" } as Awaited<ReturnType<DaemonClient["meta"]>>);
    vi.spyOn(client, "account").mockResolvedValue({ signed_in: true, subject: "u_maya", org_id: "org_1" } as Awaited<ReturnType<DaemonClient["account"]>>);
    vi.spyOn(client, "doc").mockResolvedValue({ id: "doc_own", title: "Owned", updated_at: 1, files: [], mentions: [], shared_with: [],
      design: { rev: 3, ready: true, sign_offs: [], ownership } } as unknown as Awaited<ReturnType<DaemonClient["doc"]>>);
    render(<LibraryDesign client={client} docId="doc_own" version={{ version: 1, readOnly: true }} onBack={() => {}} />);
    const strip = await screen.findByTestId("plan-ownership");
    expect(strip.querySelector("[data-action]")).toBeNull();
    // The reader goes to the live plan itself: its actions are back with it.
    fireEvent.click(await screen.findByTestId("plan-version-current"));
    await waitFor(() => expect(screen.getByTestId("plan-ownership").querySelector('[data-action="move-approved"]')).not.toBeNull());
  });

  it("a teammate's archived version never opens as the live latest with its sign-off: it says so, and opens the latest only when asked", async () => {
    const client = new FakeDaemon().client();
    vi.spyOn(client, "libraryDesignPlan").mockRejectedValue(new DaemonError("not_found", "Not this machine's plan", 404));
    const shared = vi.spyOn(client, "sharedDesign").mockReturnValue(new Promise(() => {}));
    render(<LibraryDesign client={client} docId="doc_t" version={{ version: 1, readOnly: true }} onBack={() => {}} />);
    const unavailable = await screen.findByRole("alert");
    expect(unavailable.dataset.state).toBe("version-unavailable");
    expect(shared).not.toHaveBeenCalled();
    await act(async () => fireEvent.click(screen.getByTestId("plan-version-current")));
    expect(shared).toHaveBeenCalled();
  });

  it.each([
    // Shared under the team, now on the personal org (sign-in lands there).
    ["org_team", "org_personal"],
    // Shared under a paid personal org, now on the only team seat (#575 switches there by itself).
    ["org_personal", "org_team"],
  ])("opens a plan shared under %s, which %s can't list, in its author's reader and switches back to its org", async (sharedUnder, signedIn) => {
    const plan: Plan = {
      id: "v_shared", session: "sup1", title: "Hello world", rev: 1, state: "open", markdown: "Hi", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [{ id: "only", title: "Summary", markdown: "Say hello." }],
    };
    const orgs = [
      { id: "org_personal", name: "Sam", plan: "team", personal: true, role: "owner" },
      { id: "org_team", name: "Acme", plan: "team", personal: false, role: "owner" },
      { id: "org_other", name: "Other team", plan: "team", personal: false, role: "member" },
    ];
    const as = (org: string) => ({ signed_in: true, org_id: org, role: "owner", orgs: orgs.map((o) => ({ ...o, current: o.id === org })) });
    const daemon = new FakeDaemon({ account: as(signedIn), orgs: Object.fromEntries(orgs.map((o) => [o.id, { account: as(o.id), costEntitled: true }])) });
    daemon.visualRows = [{ ...visual, id: plan.id, session: plan.session, kind: "plan", title: plan.title, unread: false }];
    const client = daemon.client();
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    render(<LibraryDesign client={client} docId={plan.id} draft={{ repo: REPO, session: plan.session, shared: true, org: sharedUnder }} onBack={() => {}} />);
    await waitFor(() => expect(document.querySelector("#plan-only")).not.toBeNull());
    await act(async () => fireEvent.click(within(await screen.findByTestId("org-switch-prompt")).getByRole("button", { name: "Switch org" })));
    expect(daemon.orgSwitches).toEqual([sharedUnder]);
    expect((await client.account()).org_id).toBe(sharedUnder);
    await waitFor(() => expect(screen.queryByTestId("org-switch-prompt")).toBeNull());
  });

  // A share from before its org was recorded: no guessing at the one team, active or not; Account, where the author picks.
  it.each(["org_team", "org_personal"])("sends the author of a plan shared under an unrecorded org, signed in to %s, to Account", async (signedIn) => {
    const plan: Plan = {
      id: "v_legacy", session: "sup1", title: "Hello world", rev: 1, state: "open", markdown: "Hi", created_at: now, queued: 0,
      lede: "", split: [], decisions: [], sections: [{ id: "only", title: "Summary", markdown: "Say hello." }],
    };
    const orgs = [
      { id: "org_personal", name: "Sam", plan: "team", personal: true, role: "owner" },
      { id: "org_team", name: "Acme", plan: "team", personal: false, role: "owner" },
    ];
    const as = (org: string) => ({ signed_in: true, org_id: org, role: "owner", orgs: orgs.map((o) => ({ ...o, current: o.id === org })) });
    const daemon = new FakeDaemon({ account: as(signedIn), orgs: Object.fromEntries(orgs.map((o) => [o.id, { account: as(o.id), costEntitled: true }])) });
    daemon.visualRows = [{ ...visual, id: plan.id, session: plan.session, kind: "plan", title: plan.title, unread: false }];
    const client = daemon.client();
    vi.spyOn(client, "plan").mockResolvedValue(plan);
    const openAccount = vi.fn();
    render(<LibraryDesign client={client} docId={plan.id} draft={{ repo: REPO, session: plan.session, shared: true }} onBack={() => {}} onOpenAccount={openAccount} />);
    await waitFor(() => expect(document.querySelector("#plan-only")).not.toBeNull());
    const prompt = await screen.findByTestId("org-switch-prompt");
    expect(within(prompt).queryByRole("button", { name: "Switch org" })).toBeNull();
    fireEvent.click(within(prompt).getByRole("link"));
    expect(openAccount).toHaveBeenCalledOnce();
    expect(daemon.orgSwitches).toEqual([]);
  });

  it("counts unsent picks, sends them back, and drops a read older than the verdict", async () => {
    const plan: Plan = atPhase({
      id: "v_p1", session: "sup1", title: "Org presets", rev: 1, state: "open", markdown: "…", created_at: now, queued: 2,
      lede: "One page. <img src=x onerror=alert(1)>", split: [{ id: "w1", title: "Schema", after: [] }],
      sections: [{ id: "s1", title: "Goal", markdown: "Presets per org." }, { id: "s2", title: "Risks", markdown: "A migration." }],
      decisions: [{ id: "d1", title: "Where presets live", mine: "org", options: [{ id: "org", label: "Org policy" }, { id: "repo", label: "A file in each repo" }] }],
      needs_approvers: true,
    }, "asking");
    const reads: ((p: Plan) => void)[] = [];
    const replies: ((p: Plan) => void)[] = [];
    const sent: PlanVerdict[] = [];
    const fake: VisualsClient & PlansClient & Pick<DaemonClient, "visualPage"> & Pick<PlanDocClient, "confirmPlan"> = {
      visuals: async () => [], answerVisual: async () => visual, dismissVisual: async () => visual, keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => ({}),
      visualPage: vi.fn(),
      plan: () => new Promise<Plan>((ok) => { reads.push(ok); }),
      decidePlan: (_id, verdict) => { sent.push(verdict); return new Promise<Plan>((ok) => { replies.push(ok); }); },
      approvePlanVersion: () => new Promise((ok) => { replies.push((p) => ok(versionReply(p))); }),
      confirmPlan: async (_id, rev, decision, option) => ({ ...plan, rev, decisions: plan.decisions.map((d) => d.id === decision ? { ...d, confirmed: option } : d) }),
    };
    const redirected: Plan = { ...plan, state: "redirected", verdict: { approved: false, picks: { d1: "repo" }, comments: [{ section: "s1", text: "Repo file first." }], at: now, rev: 1 } };
    const row: VisualDTO = { ...visual, id: plan.id, kind: "plan", title: plan.title, rev: 1, question: undefined, options: undefined, unread: false };
    const reader = (v: VisualDTO) => <VisualReader client={fake} visual={v} onBack={() => {}} onAnswered={() => {}} />;
    const view = render(reader(row));
    await act(async () => reads[0](plan));
    // brindle's own rendering: the agent's raw HTML stays text, and there's no frame.
    expect(screen.getByText(/onerror=alert/)).toBeTruthy();
    expect(document.querySelector("img, iframe")).toBeNull();
    const footer = within(screen.getByTestId("plan-verdict"));
    const redirect = footer.getByTestId<HTMLButtonElement>("plan-send-back");
    expect(redirect.disabled).toBe(false);
    expect(footer.queryByTestId("footer-feedback")).toBeNull();
    await act(async () => fireEvent.click(screen.getByRole("radio", { name: "A file in each repo" })));
    expect(footer.getByTestId("footer-feedback").dataset.count).toBe("1");
    // Another change to the row starts a read that is still out when the verdict lands.
    view.rerender(reader({ ...row, answer: { option: "x", note: "", at: now } }));
    const stale = reads.at(-1)!;
    await act(async () => fireEvent.click(redirect));
    expect(sent).toEqual([{ rev: 1, on_screen_version: 1, approved: false, picks: { d1: "repo" }, comments: [], note: "" }]);
    await act(async () => replies[0](redirected));
    await act(async () => stale(plan));
    expect(screen.getByTestId("plan-decided").textContent).toContain("Repo file first.");
    expect(screen.getByTestId<HTMLButtonElement>("plan-send-back").disabled).toBe(true);
    // The other order: a newer revision is read while an older verdict's reply is still out.
    // (Every verdict is followed by one more read, so the read to answer is the latest one.)
    const settled = (rev: number): Plan => ({ ...plan, rev, decisions: plan.decisions.map((d) => ({ ...d, confirmed: "org" })) });
    const latest = (p: Plan) => act(async () => reads[reads.length - 1](p));
    view.rerender(reader({ ...row, rev: 2 }));
    await latest(settled(2));
    // Approve pressed on revision 2; its reply names revision 2 and lands after revision 3 is read: dropped.
    await act(async () => fireEvent.click(screen.getByTestId("plan-approve")));
    view.rerender(reader({ ...row, rev: 3 }));
    await latest(settled(3));
    await act(async () => replies[1](atPhase({ ...plan, rev: 2 }, "approved")));
    expect(screen.getByTestId("plan-doc").dataset.revision).toBe("3");
    expect(screen.getByTestId("plan-approve")).toBeTruthy();
    // Reopened later, a decided plan shows the alternative the person sent, not the supervisor's.
    view.unmount();
    render(reader(row));
    await latest(redirected);
    expect(screen.getByRole("radio", { name: "A file in each repo" }).getAttribute("aria-checked")).toBe("true");
    expect(screen.getByRole("radio", { name: /Org policy/ }).getAttribute("aria-checked")).toBe("false");
  });

  it("a design doc's restated ask is corrected with a comment on it, and its Tasks tab flags a file two workers change", async () => {
    const plan: Plan = {
      id: "v_p2", session: "sup1", title: "Cloud workers", rev: 1, state: "open", markdown: "…", created_at: now, queued: 0,
      ask: "Pro users close the laptop and come back to reviewed PRs.", lede: "Three workers.",
      sections: [{ id: "s1", title: "Risks", markdown: "Sign-in rules." }],
      decisions: [{ id: "where", title: "Where should cloud workers run?", mine: "own", options: [
        { id: "own", label: "Your own server", pros: ["No compute cost"], cons: ["They set up a machine"], touches: ["spawn.py", "tmux.py"] },
        { id: "hosted", label: "PawDelta-hosted", pros: ["One click"], cons: ["We hold their code"] },
      ] }],
      split: [
        { id: "w1", title: "Remote launch", after: [], files: ["spawn.py", "tmux.py"], test: "test_remote_spawn" },
        { id: "w2", title: "Pro gate", after: [], files: ["pro/account.py", "spawn.py"] },
      ],
    };
    const sent: PlanVerdict[] = [];
    const anchors: unknown[] = [];
    let current = plan;
    const fake: VisualsClient & PlansClient & Pick<DaemonClient, "visualPage"> & Pick<PlanDocClient, "commentPlan" | "confirmPlan"> = {
      visuals: async () => [], answerVisual: async () => visual, dismissVisual: async () => visual, keepVisual: async () => visual, unkeepVisual: async () => visual, markVisualRead: async () => ({}),
      visualPage: vi.fn(),
      plan: async () => current,
      decidePlan: async (_id, verdict) => { sent.push(verdict); return { ...current, state: "redirected" }; },
      confirmPlan: async (_id, _rev, decision, option) => (current = { ...current,
        decisions: current.decisions.map((d) => d.id === decision ? { ...d, confirmed: option } : d) }),
      commentPlan: async (_id, rev, anchor, text) => {
        anchors.push(anchor);
        return (current = { ...current, threads: [{ id: 1, kind: "comment", rev, author: "person", text, status: "open", at: now, anchor: { ...anchor, state: "current" } }] });
      },
    };
    const row: VisualDTO = { ...visual, id: plan.id, kind: "plan", title: plan.title, rev: 1, question: undefined, options: undefined, unread: false };
    render(<VisualReader client={fake} visual={row} onBack={() => {}} onAnswered={() => {}} />);
    await screen.findByText("Three workers.");
    // The restated ask folds behind the status line's "The brief"; Correct it is a comment on the ask.
    fireEvent.click(screen.getByRole("button", { name: /The brief/ }));
    fireEvent.click(within(screen.getByTestId("plan-ask")).getByRole("button", { name: "Correct it" }));
    const draft = screen.getByTestId("thread-draft");
    fireEvent.change(within(draft).getByRole("textbox"), { target: { value: "Teams too." } });
    await act(async () => fireEvent.click(within(draft).getByRole("button", { name: "Comment" })));
    expect(anchors).toEqual([{ kind: "section", section: "ask" }]);
    expect(screen.getByTestId("thread-1").textContent).toContain("Teams too.");
    // The decision as a table: the supervisor's pick is the one picked, with its trade-offs and what it touches.
    const own = screen.getByRole("radio", { name: "Your own server" });
    expect(own.getAttribute("aria-checked")).toBe("true");
    expect(own.querySelectorAll("[data-tradeoff='pro']").length).toBe(1);
    expect(own.querySelectorAll("[data-tradeoff='con']").length).toBe(1);
    expect(within(own).getByText("tmux.py")).toBeTruthy();
    await act(async () => fireEvent.click(screen.getByRole("radio", { name: "PawDelta-hosted" })));
    // The split as task cards in the Tasks tab: a file two workers change is flagged before approval.
    fireEvent.click(screen.getByRole("tab", { name: "Tasks" }));
    const w1 = screen.getByTestId("task-w1");
    expect(within(w1).getByText("tmux.py").getAttribute("data-overlap")).toBeNull();
    expect(within(w1).getByText(/spawn\.py/).getAttribute("data-overlap")).toBe("true");
    expect(screen.getByTestId("split-overlaps").textContent).toContain("spawn.py is in w1 and w2");
    expect(screen.getByTestId("plan-verdict").textContent).toContain("1 file is in more than one worker");
    // The comment and changed pick are both waiting to go back to the supervisor.
    expect(screen.getByTestId("footer-feedback").dataset.count).toBe("2");
    await act(async () => fireEvent.click(screen.getByTestId("plan-send-back")));
    expect(sent).toEqual([{ rev: 1, on_screen_version: null, approved: false, picks: { where: "hosted" }, comments: [], note: "" }]);
  });
});

describe("export snapshot", () => {
  it("keeps replaced choices responsive after restoring their spacing", () => {
    const frame = document.body.appendChild(document.createElement("iframe"));
    try {
      const doc = frame.contentDocument!;
      doc.documentElement.innerHTML = `<head><style>
        .opts button { display: grid; padding: 14px 18px; }
        button.fixed { width: 240px; height: 48px; }
      </style></head><body><div class="opts"><button class="fluid">Fluid</button>
        <button class="fixed">Fixed</button></div></body>`;
      let width: "narrow" | "viewed" | "wide" = "viewed";
      const html = inlineStyles(doc, "light", (element, pseudo) => {
        const original = element.localName === "button";
        const style = doc.defaultView!.getComputedStyle(element);
        const fixed = element.classList.contains("fixed");
        const fluid = element.classList.contains("fluid");
        const available = { narrow: 390, viewed: 852, wide: 1400 }[width];
        return { getPropertyValue: (name) => {
          if (pseudo) return "";
          if (fluid && name === "grid-template-columns") return `${available - (original ? 36 : 4)}px`;
          if ((fixed || fluid) && name === "width") {
            if (!original) return `${available - 4}px`;
            return fixed ? "240px" : `${available}px`;
          }
          if ((fixed || fluid) && name === "height") {
            if (original && fixed) return "48px";
            return original || style.paddingTop === "14px" ? "40px" : "12px";
          }
          return style.getPropertyValue(name);
        } };
      }, (to) => { width = to; }, {
        replace: (snapshot) => new Map(Array.from(snapshot.querySelectorAll("button"), (button) => {
          const span = snapshot.createElement("span");
          span.className = button.className;
          span.textContent = button.textContent;
          button.replaceWith(span);
          return [button, span];
        })),
      });
      const result = new DOMParser().parseFromString(html, "text/html");
      const rules = result.head.lastElementChild!.textContent!;
      const literals = (selector: string) => Array.from(result.querySelector(selector)!.classList)
        .flatMap((name) => [...rules.matchAll(new RegExp(`\\.${name}\\{([^}]*)\\}`, "g"))].map((match) => match[1]))
        .join(";");
      expect(literals(".fluid")).toContain("padding-top:14px !important");
      expect(literals(".fluid")).toContain("grid-template-columns:minmax(0, 816fr) !important");
      expect(literals(".fluid")).not.toMatch(/(?:^|;)(?:width|(?:min-)?height):/);
      const fixed = literals(".fixed");
      expect(fixed).toMatch(/(?:^|;)width:240px !important/);
      expect(fixed).toMatch(/(?:^|;)min-height:48px !important/);
      expect(fixed).not.toMatch(/(?:^|;)height:/);
    } finally {
      frame.remove();
    }
  });

  it.each([
    { grid: "two fluid columns", narrow: "188px 188px", viewed: "419px 419px", wide: "693px 693px", exported: "none",
      expected: "minmax(0, 419fr) minmax(0, 419fr)" },
    { grid: "a fixed column beside a fluid column", narrow: "200px 176px", viewed: "200px 638px", wide: "200px 1186px", exported: "none",
      expected: "200px minmax(0, 638fr)" },
    { grid: "an implicit single column", narrow: "352px", viewed: "814px", wide: "1362px", exported: "852px",
      expected: "minmax(0, 814fr)" },
    { grid: "a different column count at narrow widths", narrow: "200px", viewed: "200px 638px", wide: "200px 1186px", exported: "none",
      expected: "minmax(0, 200fr) minmax(0, 638fr)" },
    { grid: "a card with a centred child", narrow: "188px", viewed: "419px", wide: "693px", exported: "none",
      expected: "minmax(0, 419fr)", margins: true },
  ])("keeps $grid responsive when it needs a literal", ({ narrow, viewed, wide, exported, expected, margins }) => {
    const frame = document.body.appendChild(document.createElement("iframe"));
    try {
      const doc = frame.contentDocument!;
      doc.head.innerHTML = '<style>[data-grid] { width: 95%; }'
        + (margins ? '[data-grid] p { margin:0 auto } [data-fixed] { margin:0 16px }' : '') + '</style>';
      doc.body.innerHTML = '<div data-grid><p>Text that wraps at narrow widths</p>'
        + (margins ? '<p data-fixed>Fixed spacing</p>' : '') + '</div>';
      let width: "narrow" | "viewed" | "wide" = "viewed";
      const widths = { narrow, viewed, wide };
      const html = inlineStyles(doc, "light", (element, pseudo) => ({ getPropertyValue: (name) => {
        if (pseudo) return "";
        const authored = Boolean(doc.head.firstElementChild!.textContent);
        if (margins && element.localName === "p" && /^margin-(left|right)$/.test(name)) {
          return authored ? (element.hasAttribute("data-fixed") ? "16px" : { narrow: "8px", viewed: "59.5px", wide: "196.5px" }[width]) : "0px";
        }
        if (!element.hasAttribute("data-grid")) return "";
        if (name === "display") return "grid";
        if (name === "grid-template-columns") return authored ? widths[width] : exported;
        if (name === "grid-template-rows") return width === "narrow" ? "48px" : "24px";
        return "";
      } }), (to) => { width = to; });
      expect(html).toContain(`grid-template-columns:${expected} !important`);
      expect(html).not.toContain("grid-template-rows:");
      if (margins) {
        expect(html).toContain("margin-right:auto !important;margin-left:auto !important");
        expect(html).toContain("margin-right:16px !important;margin-left:16px !important");
      }
    } finally {
      frame.remove();
    }
  });

  it.each(["light", "dark"] as const)("writes computed %s values as shared literal classes, replacing the page's own", (scheme) => {
    const isDark = scheme === "dark";
    // A frame's document, as in computedSnapshot (jsdom only parses stylesheets in a browsing context).
    const frame = document.body.appendChild(document.createElement("iframe"));
    const doc = frame.contentDocument!;
    doc.documentElement.innerHTML = `<head><style>.pill{color:var(--ink);padding:2px 8px;border-radius:999px}
      @media (prefers-color-scheme:light){:root{--ink:#222}}
      div[data-grid]{display:grid;gap:var(--space);padding-left:var(--side);grid-template-columns:var(--cols)}
      .half{grid-template-columns:25% 25%}.shape{fill:url(#g);marker-end:url(#a)}</style></head>
      <body><p><span class="pill" style="background:var(--soft);width:5%">fixed</span><span class="pill">open</span></p>
      <div data-grid=""><div>A</div></div><div class="half"><div>B</div></div>
      <table><tr><td>cell</td></tr></table><svg><path d="M0 0" class="shape" stroke="var(--ink)" marker-end="url(#a)" style="fill:red"></path>
      <g class="group"><path class="leaf" d="M1 1"></path></g></svg></body>`;
    const media = (doc.styleSheets[0].cssRules[1] as CSSMediaRule).media;
    let width: "narrow" | "wide" | "viewed" = "viewed";
    // While the export is rehearsed only what the sanitiser keeps is in the page: not div[data-grid].
    const rehearsing = () => !Array.from(doc.querySelectorAll("style")).some((style) => style.textContent?.includes("data-grid"));
    // The page's colour-scheme rule is what decides the scheme here, as it does in a browser.
    const values = (element: Element, pseudo?: string): Record<string, string> => {
      const dark = /^\s*not\s+all\s*$/i.test(media.mediaText) || /max-width:\s*0px/i.test(media.mediaText);
      const tag = element.localName;
      if (pseudo === "::before" && tag === "p") return { content: '"0.6.3"', color: dark ? "rgb(9, 9, 9)" : "rgb(8, 8, 8)" };
      // A pseudo-element only one scheme has: dark's "new" after the pill, light's "old" before the cell.
      if (pseudo === "::after" && tag === "span" && dark) return { content: '"new"', color: "rgb(7, 7, 7)" };
      if (pseudo === "::before" && tag === "td" && !dark) return { content: '"old"' };
      if (pseudo) return { content: "none" };
      if (tag === "html") return { color: dark ? "rgb(255, 255, 255)" : "rgb(0, 0, 0)" };
      if (element.parentElement === doc.documentElement && tag === "span") {
        return { "background-color": dark ? "rgb(18, 18, 18)" : "rgb(255, 255, 255)" };
      }
      if (tag === "span") return { color: dark ? "rgb(2, 2, 2)" : "rgb(1, 1, 1)", "background-color": dark ? "rgb(3, 3, 3)" : "rgba(0, 0, 0, 0)",
        "border-top-style": "none", "border-top-width": "3px", "border-top-left-radius": "999px" };
      // Layout from a selector and variables the sanitiser can't keep: a padding of 5vw (it moves
      // with the window) and columns that differ by scheme. Rehearsed, neither is there.
      if (element.hasAttribute("data-grid")) return { display: "grid", "row-gap": "16px", "padding-top": "16px",
        "padding-left": rehearsing() ? "0px" : { narrow: "30px", viewed: "50px", wide: "120px" }[width],
        "grid-template-columns": rehearsing() ? "none" : dark ? "400px 600px" : { narrow: "200px 200px", viewed: "500px 500px", wide: "1150px 1150px" }[width] };
      // Percentage columns from a rule the sanitiser keeps: rehearsed, they come out the same.
      if (element.classList.contains("half")) return { "grid-template-columns": { narrow: "100px 100px", viewed: "250px 250px", wide: "600px 600px" }[width] };
      if (tag === "td") return { "border-bottom-style": "solid", "border-bottom-width": "1px", "border-bottom-color": dark ? "rgb(6, 6, 6)" : "rgb(5, 5, 5)" };
      // A group and a shape inside it, each with a gradient that differs by scheme.
      if (tag === "g") return { fill: dark ? 'url("#gd")' : 'url("#gl")' };
      if (element.classList.contains("leaf")) return { fill: dark ? 'url("#cd")' : 'url("#cl")' };
      // A gradient that differs by scheme, an arrowhead only dark has, and another document's marker;
      // the page's inline fill is what dark's own stylesheet overrode.
      if (tag === "path") return { fill: dark ? 'url("#h")' : 'url("about:blank#g")', "marker-end": dark ? 'url("#a")' : "none",
        "marker-start": 'url("https://evil.test/s.svg#a")', stroke: "rgb(4, 4, 4)", "stroke-dasharray": "4 3" };
      return {};
    };
    const html = inlineStyles(doc, scheme, (element, pseudo) => ({ getPropertyValue: (name) => values(element, pseudo)[name] ?? "" }), (to) => { width = to; });
    const named = (tag: string, prefix = "brindle-s") => {
      const found = [...html.matchAll(new RegExp(`<${tag}[^>]*?(${prefix}\\d+)`, "g"))].map((m) => m[1]);
      return { all: found, rule: (pseudo = "") => new RegExp(`\\.${found[0]}${pseudo}\\{([^}]*)\\}`).exec(html)?.[1] };
    };
    expect(named("html").rule()).toBe(isDark
      ? "color:rgb(255, 255, 255);background-color:rgb(18, 18, 18)"
      : "color:rgb(0, 0, 0);background-color:rgb(255, 255, 255)");
    const span = named("span");
    expect(new Set(span.all).size).toBe(1);
    expect(span.all).toHaveLength(2);
    expect(span.rule()).toBe(isDark
      ? "color:rgb(2, 2, 2);background-color:rgb(3, 3, 3);border-top-left-radius:999px"
      : "color:rgb(1, 1, 1);border-top-left-radius:999px");
    expect(named("p").rule("::before")).toBe(`content:"0.6.3";color:${isDark ? "rgb(9, 9, 9)" : "rgb(8, 8, 8)"}`);
    expect(named("td").rule()).toBe(`border-bottom-style:solid;border-bottom-width:1px;border-bottom-color:${isDark ? "rgb(6, 6, 6)" : "rgb(5, 5, 5)"}`);
    expect(span.rule("::after")).toBe(isDark ? 'content:"new";color:rgb(7, 7, 7)' : undefined);
    expect(named("td").rule("::before")).toBe(isDark ? undefined : 'content:"old"');
    // Sized values the export would lose are written as the viewed literals above the
    // page; fixed ones (the padding-top) and ones a kept rule reproduces (25% columns) aren't.
    const grid = named('div data-grid=""');
    expect(grid.rule()).toBe("display:grid;row-gap:16px");
    expect(named('div data-grid=""', "brindle-z").rule()).toBe(
      `padding-left:50px !important;grid-template-columns:${isDark ? "400px 600px" : "minmax(0, 500fr) minmax(0, 500fr)"} !important`);
    expect(html).not.toMatch(/<div class="half[^"]*brindle-z/);
    expect(html).toMatch(/\.half \{\s*grid-template-columns: 25% 25%;?\s*\}/);
    expect(named("path").rule()).toBe("stroke:rgb(4, 4, 4);stroke-dasharray:4 3");
    // Each SVG shape keeps the selected references to the page's own ids.
    const result = new DOMParser().parseFromString(html, "text/html");
    expect(result.querySelectorAll("path")).toHaveLength(2);
    const shape = result.querySelector(".shape")!;
    expect(shape.getAttribute("fill")).toBe(isDark ? "url(#h)" : "url(#g)");
    expect(shape.getAttribute("marker-end")).toBe(isDark ? "url(#a)" : null);
    expect(shape.hasAttribute("style")).toBe(false);
    expect(result.querySelector(".group")?.getAttribute("fill")).toBe(isDark ? "url(#gd)" : "url(#gl)");
    expect(result.querySelector(".group .leaf")?.getAttribute("fill")).toBe(isDark ? "url(#cd)" : "url(#cl)");
    expect(html).not.toMatch(/brindle-light|brindle-dark|prefers-color-scheme/);
    expect(html).not.toContain("marker-start");
    // The page keeps what the captured values don't replace; its own colours, radii, layout values
    // and references are gone, and its scheme switch is restored.
    expect(html).toMatch(/\.pill \{\s*padding: 2px 8px;?\s*\}/);
    expect(html).not.toContain("color: var(--ink)");
    expect(html).not.toContain("var(--soft)");
    expect(html).not.toContain("var(--space)");
    expect(html).not.toMatch(/marker-end: url|fill: url/);
    expect(html).toContain('style="width: 5%;"');
    expect(media.mediaText).toMatch(/prefers-color-scheme: ?light/);
    expect(doc.documentElement.getAttribute("style")).toBeNull();
    frame.remove();
  });

  it("renders the snapshot inert: nothing active, no outside reference, a refusing policy first", () => {
    const { source, empty } = inertSource(`<html><head><meta http-equiv="refresh" content="0;url=https://evil.test"><link rel="stylesheet" href="https://evil.test/a.css"></head>
      <body onload="alert(1)"><script>alert(1)</script><iframe srcdoc="x"></iframe><p onclick="alert(1)">kept</p>
      <img src="https://evil.test/t.png"><img src="data:image/png;base64,AAAA"><svg><use href="#a" xlink:href="https://evil.test/s.svg#a"></use></svg>
      <a href="javascript:alert(1)">link</a></body></html>`);
    const doc = new DOMParser().parseFromString(source, "text/html");
    expect(source.startsWith("<!doctype html>")).toBe(true);
    expect(doc.head.firstElementChild?.getAttribute("http-equiv")).toBe("Content-Security-Policy");
    expect(doc.head.firstElementChild?.getAttribute("content")).toMatch(/^default-src 'none';/);
    expect(doc.querySelectorAll("meta")).toHaveLength(1);
    expect(source).not.toMatch(/<script|<iframe|<link|onload|onclick|evil\.test|javascript:/);
    expect(source).toContain('src="data:image/png;base64,AAAA"');
    expect(source).toContain('href="#a"');
    expect(doc.querySelector("p")?.textContent).toBe("kept");
    expect(empty).toBe(false);
  });

  it("relays a snapshot once the frame has rendered it, and drops one the reader moved on from", async () => {
    native.enabled = true;
    vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
    vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
    native.invoke.mockImplementation(async (command, args) => command === "visual_open" ? `visual:${(args as { id: string }).id}:r1` : undefined);
    const got: [unknown, VisualSource][] = [];
    const first: VisualSource = { kind: "session", id: "v_1", rev: 1 };
    const second: VisualSource = { kind: "session", id: "v_2", rev: 1 };
    const page = (source: VisualSource, attempt: number) => <VisualFrame source={source} title="Visual" snapshotRequest={attempt} onMessage={(m, from) => got.push([m, from])} />;
    const snapshot = (id: string, html: string, attempt = 1) => ({ payload: { label: `visual:${id}:r1`, visual: { kind: "revision", id, rev: 1 }, message: { type: "brindle.snapshot", attempt, html } } });
    document.documentElement.dataset.theme = "dark";
    const view = render(page(first, 1));
    try {
      await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_snapshot", expect.objectContaining({ attempt: 1 })));
      document.documentElement.dataset.theme = "light";
      await act(async () => {
        native.events.get("visual:message")!(snapshot("v_1", `<style>
          html[data-theme="dark"] body{background:#121212;color:#fff}
          html[data-theme="light"] body{background:#fff;color:#121212}
        </style><style media="not all" data-brindle-media="(prefers-color-scheme: dark)">body{width:80%}</style><p>one</p>`));
        const frame = document.querySelector<HTMLIFrameElement>('iframe[aria-hidden="true"]')!;
        const doc = frame.contentDocument!;
        doc.documentElement.innerHTML = new DOMParser().parseFromString(frame.srcdoc, "text/html").documentElement.innerHTML;
        const getStyle = doc.defaultView!.getComputedStyle.bind(doc.defaultView);
        vi.spyOn(doc.defaultView!, "getComputedStyle").mockImplementation((element, pseudo) =>
          pseudo ? doc.createElement("span").style : getStyle(element));
        fireEvent.load(frame);
      });
      expect(got).toHaveLength(1);
      expect(got[0]).toEqual([expect.objectContaining({ type: "brindle.snapshot", attempt: 1 }), first]);
      const { html } = got[0][0] as { html: string };
      expect(html).toContain("background-color:rgb(18, 18, 18)");
      expect(html).toMatch(/width:\s*80%/);
      expect(html).not.toContain("prefers-color-scheme");
    } finally {
      delete document.documentElement.dataset.theme;
    }
    // Asked for, then the reader moved to another visual while the frame was still rendering it.
    view.rerender(page(first, 2));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_snapshot", expect.objectContaining({ attempt: 2 })));
    native.events.get("visual:message")!(snapshot("v_1", "<p>stale</p>", 2));
    const staleFrame = document.querySelector<HTMLIFrameElement>('iframe[aria-hidden="true"]')!;
    view.rerender(page(second, 3));
    await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_snapshot", expect.objectContaining({ attempt: 3 })));
    await act(async () => {
      fireEvent.load(staleFrame);
      native.events.get("visual:message")!(snapshot("v_2", "<p>two</p>", 3));
      const frames = Array.from(document.querySelectorAll<HTMLIFrameElement>('iframe[aria-hidden="true"]'));
      fireEvent.load(frames.find((frame) => frame !== staleFrame)!);
    });
    expect(got).toHaveLength(2);
    expect(got[1]).toEqual([{ type: "brindle.snapshot", attempt: 3, html: "<p>two</p>" }, second]);
    expect(document.querySelectorAll("iframe")).toHaveLength(0);
  });

  const keptRow = { id: "k_1", title: "Release flow", from_session_name: "Ship it", repo: REPO, answer: null, kept_at: now };
  const zoomOf = () => Number(screen.getByTestId("visual-frame").dataset.zoom);
  const mountView = async (view: string) => {
    if (view === "session") render(<VisualReader client={new FakeDaemon().client()} visual={{ ...visual, unread: false }} onBack={() => {}} onAnswered={() => {}} />);
    else {
      const client = new FakeDaemon().client();
      vi.spyOn(client, "keptVisuals").mockResolvedValue([keptRow]);
      render(<StoreContext.Provider value={createAppStore()}><KeptVisuals client={client} /></StoreContext.Provider>);
      fireEvent.click(await screen.findByTestId("kept-k_1"));
    }
  };

  it.each(["session", "library"])("zooms the %s view by buttons, keys while it has focus, and the host's wheel and pinch", async (view) => {
    await mountView(view);
    const reader = screen.getByTestId("visual-reader");
    expect(zoomOf()).toBe(1);
    fireEvent.click(screen.getByRole("button", { name: "Zoom in" }));
    expect(zoomOf()).toBe(1.25);
    fireEvent.keyDown(reader, { key: "-", metaKey: true });
    expect(zoomOf()).toBe(1);
    // Keys with focus elsewhere (another screen, a hidden reader) are not this reader's.
    fireEvent.keyDown(document.body, { key: "=", metaKey: true });
    fireEvent.keyDown(window, { key: "=", metaKey: true });
    expect(zoomOf()).toBe(1);
    fireEvent.keyDown(reader, { key: "=", metaKey: true });
    expect(zoomOf()).toBe(1.25);
    fireEvent.keyDown(reader, { key: "0", metaKey: true });
    expect(zoomOf()).toBe(1);
    const sandbox = screen.getByTestId("visual-sandbox");
    fireEvent.wheel(sandbox, { deltaY: -20, metaKey: true });
    expect(zoomOf()).toBeGreaterThan(1);
    fireEvent.click(screen.getByTestId("visual-zoom-reset"));
    fireEvent.wheel(sandbox, { deltaY: 20, ctrlKey: true });
    expect(zoomOf()).toBeLessThan(1);
    fireEvent.click(screen.getByTestId("visual-zoom-reset"));
    fireEvent.wheel(sandbox, { deltaY: -20 });
    expect(zoomOf()).toBe(1);
  });

  it.each([["session", "visual:v_8f2c:r2", { kind: "revision", id: "v_8f2c", rev: 2 }], ["library", "visual:kept:k_1", { kind: "kept", id: "k_1" }]])(
    "scales the %s page's own webview, around the pointer, for zoom the page itself asks for", async (view, label, ref) => {
      native.enabled = true;
      vi.stubGlobal("matchMedia", () => ({ addEventListener() {}, removeEventListener() {} }));
      vi.stubGlobal("ResizeObserver", class { observe() {} disconnect() {} });
      native.invoke.mockReset().mockImplementation(async (command) => command === "visual_open" ? label : undefined);
      await mountView(view);
      await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_open", expect.anything()));
      await waitFor(() => expect(native.events.has("visual:message")).toBe(true));
      await act(async () => {});
      // A pinch inside the page reaches the host as the page's message, with where it was made.
      act(() => native.events.get("visual:message")!({ payload: { label, visual: ref, message: { type: "brindle.zoom", dir: "in", factor: 1.25, x: 120, y: 80 } } }));
      await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_set_zoom", { label, zoom: 1.25 }));
      expect(native.invoke).toHaveBeenCalledWith("visual_post", { label, message: { type: "brindle.zoom.anchor", x: 120, y: 80, ratio: 0.8 } });
      // The buttons zoom the same webview.
      fireEvent.click(screen.getByTestId("visual-zoom-reset"));
      await waitFor(() => expect(native.invoke).toHaveBeenCalledWith("visual_set_zoom", { label, zoom: 1 }));
    });
});

describe("visual theme", () => {
  const DARK = "--canvas:#080d0b;--ink:#e8f0eb";
  const LIGHT = "--canvas:#f4f6f6;--ink:#0e1716";
  const shapes = {
    darkFirst: `:root{${DARK};color-scheme:dark}
      @media (prefers-color-scheme:light){:root:not([data-theme="dark"]){${LIGHT};color-scheme:light}}
      :root[data-theme="light"]{${LIGHT};color-scheme:light}`,
    lightFirst: `:root{${LIGHT};color-scheme:light}
      @media (prefers-color-scheme:dark){:root:not([data-theme="light"]){${DARK};color-scheme:dark}}
      :root[data-theme="dark"]{${DARK};color-scheme:dark}`,
  };
  // The root's --canvas as a browser cascades it (jsdom doesn't evaluate @media): later wins, and
  // prefers-color-scheme answers the system's scheme unless the page rewrote it.
  const canvas = (doc: Document, system: "light" | "dark", width = 900) => {
    let value = "";
    const media = (text: string) => !/^\s*not\s+all\s*$/i.test(text)
      && Array.from(text.matchAll(/min-width:\s*(\d+)px/gi)).every((m) => width >= Number(m[1]))
      && Array.from(text.matchAll(/max-width:\s*(\d+)px/gi)).every((m) => width <= Number(m[1]))
      && Array.from(text.matchAll(/prefers-color-scheme\s*:\s*(light|dark)/gi)).every((m) => m[1] === system);
    const visit = (rules: CSSRuleList) => {
      for (const rule of Array.from(rules)) {
        // The frame's rules are of its own realm: told apart by shape, not instanceof.
        if ("media" in rule) { if (media((rule as CSSMediaRule).media.mediaText)) visit((rule as CSSMediaRule).cssRules); }
        else if ("selectorText" in rule && doc.documentElement.matches((rule as CSSStyleRule).selectorText)) {
          value = (rule as CSSStyleRule).style.getPropertyValue("--canvas").trim() || value;
        }
      }
    };
    for (const sheet of Array.from(doc.styleSheets)) visit(sheet.cssRules);
    return value;
  };

  it.each(["darkFirst", "lightFirst"] as const)("a %s page follows the app's light and dark, live, whatever the system's", async (shape) => {
    const frame = document.body.appendChild(document.createElement("iframe"));
    const page = frame.contentWindow! as typeof globalThis & Window;
    const doc = frame.contentDocument!;
    doc.documentElement.innerHTML = `<head><style>${shapes[shape]}</style></head><body>board</body>`;
    // The page's own matchMedia answers the system (jsdom has none): only the script may change that.
    let systemNow: "light" | "dark" = "dark";
    let widthNow = 900;
    const live: (() => void)[] = [];
    page.matchMedia = ((query: string) => {
      const answer = () => !/^\s*not\s+all\s*$/i.test(query)
        && Array.from(query.matchAll(/min-width:\s*(\d+)px/gi)).every((m) => widthNow >= Number(m[1]))
        && Array.from(query.matchAll(/max-width:\s*(\d+)px/gi)).every((m) => widthNow <= Number(m[1]))
        && Array.from(query.matchAll(/prefers-color-scheme\s*:\s*(light|dark)/gi)).every((m) => m[1] === systemNow);
      const listeners: ((event: { matches: boolean }) => void)[] = [];
      let last = answer();
      live.push(() => { if (answer() !== last) { last = answer(); for (const fn of listeners) fn({ matches: last }); } });
      return { media: query, get matches() { return answer(); }, addEventListener: (_: string, fn: (typeof listeners)[number]) => listeners.push(fn) };
    }) as unknown as typeof page.matchMedia;
    // The browser re-evaluates its lists, as on a resize.
    const resize = (width: number) => { widthNow = width; for (const check of live) check(); };
    new Function("window", "document", "MutationObserver", `(${pageScript.trim()})()`)(page, doc, page.MutationObserver);
    const host = () => page.dispatchEvent(new page.MessageEvent("message", { data: themeMessage(), origin: "brindle://host" }));
    // The system is the other scheme each time, as when the app is set apart from it.
    vi.stubGlobal("matchMedia", () => ({ matches: false, addEventListener() {}, removeEventListener() {} }));
    // A script's own question, and the switches it hears, follow the app too.
    const darkQuery = page.matchMedia("(prefers-color-scheme: dark)");
    const heard: boolean[] = [];
    darkQuery.addEventListener("change", (event) => heard.push(event.matches));
    for (const [app, system] of [["light", "dark"], ["dark", "light"], ["light", "dark"]] as const) {
      systemNow = system;
      document.documentElement.dataset.theme = app;
      host();
      await Promise.resolve();
      expect(canvas(doc, system)).toBe(app === "light" ? "#f4f6f6" : "#080d0b");
      expect(darkQuery.matches).toBe(app === "dark");
      expect(heard.at(-1)).toBe(app === "dark");
      expect(doc.documentElement.dataset.theme).toBe(app);
      expect(doc.documentElement.style.getPropertyValue("color-scheme")).toBe(app);
      expect(doc.documentElement.style.getPropertyPriority("color-scheme")).toBe("important");
    }
    // With the app's scheme set, the rest of a compound query still changes it, and says so.
    const narrowLight = page.matchMedia("(prefers-color-scheme: light) and (max-width: 600px)");
    const narrowed: boolean[] = [];
    narrowLight.addEventListener("change", (event) => narrowed.push(event.matches));
    resize(500);
    expect(narrowed).toEqual([true]);
    expect(narrowLight.matches).toBe(true);
    // A parked or covered webview (width 0) still answers the app's scheme, never matching the disabled branch.
    resize(0);
    expect(canvas(doc, "dark", 0)).toBe("#f4f6f6");
    expect(darkQuery.matches).toBe(false);
    resize(900);
    delete document.documentElement.dataset.theme;
    frame.remove();
  });

  // White cards with text in the browser's default: under the dark defaults it is white on white, so a
  // page with no second palette keeps its own color-scheme. The app is dark and the system light.
  it.each([
    { page: "white cards and nothing else", css: "", card: "board", follows: false },
    // A scheme condition that only picks a picture is no second palette.
    { page: "white cards and a dark-mode picture", css: "",
      card: "<picture><source media=\"(prefers-color-scheme: dark)\" srcset=\"dark.png\"><img alt=\"\"></picture>", follows: false },
    // Nor is one that only changes spacing, through a custom property no colour reads.
    { page: "white cards whose dark rules only change spacing", css: ".card{padding:var(--gap,12px)}@media (prefers-color-scheme:dark){.card{--gap:16px}}", card: "board", follows: false },
    // Nor a wider border around the same currentColor, or another background picture.
    { page: "white cards whose dark rules only thicken a currentColor border", css: ".card{border:1px solid currentColor}@media (prefers-color-scheme:dark){.card{border:2px solid currentColor}}", card: "board", follows: false },
    { page: "white cards whose dark rules only swap a background picture", css: "@media (prefers-color-scheme:dark){.card{background-image:url(dark.png)}}", card: "board", follows: false },
    // Nor a wider border through a custom property that only holds its width.
    { page: "white cards whose dark rules only widen a border through a custom property", css: ":root{--width:1px}.card{border:var(--width) solid currentColor}@media (prefers-color-scheme:dark){:root{--width:2px}}", card: "board", follows: false },
    // Nor a style attribute whose value quotes a dark rule: only a sheet holds one.
    { page: "white cards with a dark rule quoted in a style attribute", css: "",
      card: "<span style='--note:\"@media (prefers-color-scheme: dark) { color: red }\"'>board</span>", follows: false },
    // A colour named in dark counts even where it repeats one the page already uses: whether it is
    // the same colour on the same element takes the cascade. A known limit: the first of these
    // pages only thickens its border, and gets the app's color-scheme as it did before this check.
    { page: "white cards whose dark rules thicken a border in its own colour", css: "@media (prefers-color-scheme:dark){.card{border:2px solid #d0d7de}}", card: "board", follows: true },
    { page: "a ground darkened in dark as a wide-only rule already does", css: "@media (min-width:1000px){body{background:#181818}}@media (prefers-color-scheme:dark){body{background:#181818}}", card: "board", follows: true },
    { page: "a ground darkened in dark in the colour of a one-pixel gradient", css: "body{background-image:linear-gradient(#181818 0 100%);background-size:1px 1px;background-repeat:no-repeat}@media (prefers-color-scheme:dark){body{background-color:#181818}}", card: "board", follows: true },
    // Dark rules that take the card's ground away leave the browser's canvas showing: they need its dark scheme.
    { page: "white cards cleared in dark", css: "@media (prefers-color-scheme:dark){.card{background:none}}", card: "board", follows: true },
    // The browser's own colours under a scheme condition are a second palette: they need its dark scheme.
    { page: "white cards repainted in the browser's colours in dark", css: "@media (prefers-color-scheme:dark){.card{background:Canvas;color:CanvasText}}", card: "board", follows: true },
    // As is a custom property a colour reads through another.
    { page: "white cards whose ground is a custom property, redefined in dark", css: ":root{--panel:#fff;--ground:var(--panel)}.card{background:var(--ground)}@media (prefers-color-scheme:dark){:root{--panel:#202023}}", card: "board", follows: true },
    // A custom property may hold only a colour's parts, or clear the ground it gives.
    { page: "white cards whose ground is built from a custom property's parts, redefined in dark", css: ":root{--surface:255 255 255}.card{background:rgb(var(--surface))}@media (prefers-color-scheme:dark){:root{--surface:24 24 24}}", card: "board", follows: true },
    { page: "white cards whose ground is a custom property, cleared in dark", css: ":root{--surface:#fff}.card{background:var(--surface)}@media (prefers-color-scheme:dark){:root{--surface:transparent}}", card: "board", follows: true },
  ])("a page of $page takes the app's color-scheme only when it has a palette for it", ({ css, card, follows }) => {
    const frame = document.body.appendChild(document.createElement("iframe"));
    const page = frame.contentWindow! as typeof globalThis & Window;
    const doc = frame.contentDocument!;
    const html = `<head><style>.card{background:#fff;border:1px solid #d0d7de}${css}</style></head><body><div class="card">${card}</div></body>`;
    doc.documentElement.innerHTML = html;
    new Function("window", "document", "MutationObserver", `(${pageScript.trim()})()`)(page, doc, page.MutationObserver);
    vi.stubGlobal("matchMedia", (query: string) => ({ matches: /light/.test(query), addEventListener() {}, removeEventListener() {} }));
    document.documentElement.dataset.theme = "dark";
    page.dispatchEvent(new page.MessageEvent("message", { data: themeMessage(), origin: "brindle://host" }));
    expect(doc.documentElement.dataset.theme).toBe("dark");
    expect(doc.documentElement.style.getPropertyValue("color-scheme")).toBe(follows ? "dark" : "");
    // The app's reader and export decide the same way.
    expect(paintsOneScheme(new DOMParser().parseFromString(html, "text/html"))).toBe(!follows);
    delete document.documentElement.dataset.theme;
    frame.remove();
  });

  // The app's theme arrives before the page has styled itself: the page's own inline color-scheme outlives the app's.
  it.each([
    { set: "before the app's theme arrived", early: true },
    { set: "together with its palette", early: false },
  ])("keeps a one-scheme page's own inline color-scheme, set $set", async ({ early }) => {
    const frame = document.body.appendChild(document.createElement("iframe"));
    const page = frame.contentWindow! as typeof globalThis & Window;
    const doc = frame.contentDocument!;
    const root = doc.documentElement.style;
    doc.documentElement.innerHTML = "<head></head><body>board</body>";
    if (early) root.setProperty("color-scheme", "dark");
    new Function("window", "document", "MutationObserver", `(${pageScript.trim()})()`)(page, doc, page.MutationObserver);
    document.documentElement.dataset.theme = "light";
    page.dispatchEvent(new page.MessageEvent("message", { data: themeMessage(), origin: "brindle://host" }));
    expect(root.getPropertyValue("color-scheme")).toBe("light");
    // The page finishes styling: dark cards, and no light variant of them.
    if (!early) root.setProperty("color-scheme", "dark");
    doc.head.appendChild(doc.createElement("style")).textContent = ".card{background:#111;color:#eee}";
    // The script's pass over the change puts data-theme back, then settles the color-scheme.
    doc.documentElement.removeAttribute("data-theme");
    await waitFor(() => expect(doc.documentElement.dataset.theme).toBe("light"));
    expect(root.getPropertyValue("color-scheme")).toBe("dark");
    expect(root.getPropertyPriority("color-scheme")).toBe("");
    delete document.documentElement.dataset.theme;
    frame.remove();
  });
});
