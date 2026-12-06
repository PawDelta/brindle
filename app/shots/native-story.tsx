/* Dev only: the drawn session view (screens/Session/Native) played as a story, for the
   tidy-notes GIF: native-conversation.html?f=story loads it, and native-conversation-shots.mjs
   --scene story plays it (native-story-capture.mjs). The real Header, ProviderSurface and
   ChatBox, fed over a fake events socket a step at a time by the capture:

     window.story.feed(n, text?, upTo?)  the lead's log up to its n-th event, and text's first upTo
                                         characters streamed after it
     window.story.open("dev2")           the worker's chat (its whole log at once, as opening it does)
     window.story.texts                  what the person types and the lead streams

   The two rows in the sidebar's place are only this page's way to switch chats. ?theme=light|dark
   &size=gif: the GIF's frame, 1000 wide with a slim sidebar so the text reads at GIF size, under a
   caption strip (#caption, #caption-step, #caption-text) the capture writes each step's words into. */

import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import type { DaemonClient } from "../src/api/client";
import { DaemonContext } from "../src/api/context";
import type { AgentDTO } from "../src/api/schema";
import { applyTheme } from "../src/components/ThemeToggle";
import { button } from "../src/components/ui";
import type { CliStatus } from "../src/store/overview";
import { ChatBox } from "../src/screens/Session/Chat/ChatBox";
import { nativeChat } from "../src/screens/Session/Native/chat";
import type { NativeDelta, NativeEvent } from "../src/screens/Session/Native/events";
import { log, WORKER_BUSY } from "../src/screens/Session/Native/fixtures";
import { Header } from "../src/screens/Session/Native/Header";
import { ProviderSurface } from "../src/screens/Session/ProviderSurface";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "dark" ? "dark" : "light");
// &bubbles=1: brindle's messages to a worker drawn as bubbles, a render prototype (native-bubbles.css).
// &bubbles=pill|chat|named: the second round's three bubble designs (native-bubbles-v2.css).
// &bubbles=round|bare|rail|light: the third round, four calmer takes on the Pill (native-bubbles-v3.css,
// over the Pill's own styles); &outline=1 outlines each filled shape, for the diagnosis still.
const DESIGNS = ["pill", "chat", "named"];
const CALMER = ["round", "bare", "rail", "light"];
const calmer = CALMER.find((d) => d === params.get("bubbles"));
const outlined = params.get("outline") === "1";
const design = calmer ? "pill" : DESIGNS.find((d) => d === params.get("bubbles"));
const bubbles = params.get("bubbles") === "1";
const gif = params.get("size") === "gif";
const v3 = () => (calmer || outlined ? import("./native-bubbles-v3.css") : undefined);
const styled = design ? import("./native-bubbles-v2.css").then(v3) : bubbles ? import("./native-bubbles.css") : Promise.resolve();
const styleClass = [design ? `bubbles-${design}` : bubbles ? "bubbles" : "", calmer ? `v3-${calmer}` : "", outlined ? "outlined" : ""].filter(Boolean).join(" ");

type Draft = Parameters<typeof log>[0][number];
const call = (id: string, name: string, args: Record<string, unknown>, at: number): Draft => ({ type: "tool_call", id, name, arguments: args, at });
const result = (id: string, name: string, content: string, at: number): Draft => ({ type: "tool_result", tool_call_id: id, name, content, is_error: false, at });
const said = (content: string, at: number): Draft => ({ type: "assistant", content, stop_reason: "end_turn", tool_calls: [], at });
const end = (steps: number, at: number): Draft => ({ type: "turn_end", reason: "done", steps, at });

/* What the capture script types and streams (story.texts). */
const ASK = "Add a farewell line to app.py. Use one worker.";
const HANDED = "I've given this to a developer on `feat/farewell`. I'll tell you once it's reviewed and merged.";
const RESULT = "The farewell line is in app.py: reviewed, merged, and the tests pass. It prints once on every exit, errors included.";

/* The lead's log, as the loop records it: the person's ask and the hand-off; brindle's note that the
   worker started; the worker's question and the lead's answer; the pipeline's merge note (with the
   worker as brindle recorded it), the lead's words on it; the milestone. */
const LEAD = log([
  { type: "turn_start", content: ASK, sender: "person", at: 0 },
  call("b1", "assign", { task: "Add a farewell line to app.py" }, 1),
  result("b1", "assign", "Started worker 0ca045c4 (developer) in workspace 7e1b09c2 on branch feat/farewell.", 3),
  said(HANDED, 4), end(1, 4),                                                                                  // 4, 5
  { type: "turn_start", content: "Started worker 0ca045c4 (developer) for task 54af50d5 on branch feat/farewell.", sender: "brindle", at: 5 },
  said("Noted.", 6), end(1, 6),                                                                                // 6..8
  { type: "turn_start", content: "Should the farewell go to stdout or stderr?", sender: "developer agent 0ca045c4", at: 40 },
  call("b2", "send_message", { to_agent_id: "0ca045c4", message: "stderr, so piped output stays clean." }, 41),
  result("b2", "send_message", "delivered", 42), end(1, 42),                                                   // 9..12
  { type: "turn_start", content: "[brindle pipeline] Merged feat/farewell into brindle/session-71 (+3 -0). Removing the worktree. Worker: the farewell line is in app.py and the tests pass.", sender: "developer agent 0ca045c4", worker: { who: "developer", branch: "feat/farewell", seconds: 85 }, at: 160 },
  call("b5", "check_milestone", {}, 161),
  result("b5", "check_milestone", "Milestone 1 passed: uv run pytest tests/test_app.py -q", 163),               // 13..15
  said(RESULT, 165), end(1, 165),                                                                              // 16, 17
  { type: "turn_start", content: "Milestone 1 passed. Every milestone has passed; brindle is auditing the goal.", sender: "brindle", at: 170 },
  said("Noted.", 171), end(1, 171),                                                                            // 18..20
] as Draft[]);

/* Streamed text: the reply in pieces of PIECE characters after the event `after`, numbered the same way
   on every feed, so a later feed's pieces are new deltas (turns.withDeltas reads each dseq once). */
const PIECE = 4;
const stream = (text: string, after: number, upTo: number): NativeDelta[] =>
  (text.slice(0, upTo).match(new RegExp(`.{1,${PIECE}}`, "gs")) ?? []).filter((p, i, all) => i < all.length - 1 || p.length === PIECE || upTo >= text.length).map((piece, i) => ({ v: 1, type: "delta", after, dseq: i + 1, ts: 0, text: piece }));

const idle: CliStatus = { glyph: "○", label: "idle", style: "ok", needs: false };
const working: CliStatus = { glyph: "●", label: "Working", style: "busy", needs: false };
const AGENTS: Record<string, { agent: AgentDTO; name: string; model: string; where: string }> = {
  lead1: {
    name: "brindle", model: "Claude Sonnet 5.5", where: "ledger · brindle/session-71",
    agent: { id: "lead1", provider: "native", surface: "native", profile: "brindle", window: "s:@1", status: "idle", route: "Anthropic API", local: false, tokens_total: 9_400, cost_usd: 0.04 } as AgentDTO,
  },
  dev2: {
    name: "developer", model: "Claude Sonnet 5.5", where: "ledger · feat/farewell",
    agent: { id: "dev2", provider: "native", surface: "native", profile: "developer", window: "s:@2", status: "idle", route: "Anthropic API", local: false, tokens_total: 18_300, cost_usd: 0.07, parent_id: "lead1" } as AgentDTO,
  },
};

/* The story's own clock, so a running call's time reads from the log. */
let clock = LEAD[0].ts;
Date.now = () => clock * 1000;

/* The events socket: the follow's first frame (the token) is answered with what the agent's log has
   so far; the lead's later events arrive as story.feed sends them. */
let fed = 0;
const sockets = new Set<FixtureSocket>();
class FixtureSocket {
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  readonly agent: string;
  constructor(readonly url: string) {
    this.agent = new URL(url).searchParams.get("agent") ?? "";
    sockets.add(this);
    queueMicrotask(() => this.onopen?.({}));
  }
  send() {
    this.push(this.agent === "dev2" ? WORKER_BUSY : LEAD.slice(0, fed), []);
  }
  push(events: NativeEvent[], deltas: NativeDelta[]) {
    this.onmessage?.({ data: JSON.stringify({ type: "agent_events", agent_id: this.agent, events, deltas }) });
  }
  close() {
    sockets.delete(this);
  }
}
(window as unknown as { WebSocket: unknown }).WebSocket = FixtureSocket;

const client = {
  token: "shot",
  eventsUrl: (_since: number, _repo?: string, follow?: { agent: string }) => `ws://shots/v1/events?agent=${follow?.agent ?? ""}`,
  agent: async (id: string) => AGENTS[id].agent,
  answerNativePermission: async () => ({}),
  inboxAction: async () => ({}),
  resendNative: async () => ({ delivered: true }),
  attach: async () => ({ paths: [], text: "" }),
  message: async () => ({}),
} as unknown as DaemonClient;
const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };

let setOpen: (id: string) => void = () => {};
let setFed: (n: number) => void = () => {};

(window as unknown as { story: unknown }).story = {
  texts: { ASK, HANDED, RESULT },
  /* The lead's log up to its n-th event (1-based), then `text`'s first `upTo` characters streamed after it. */
  feed(n: number, text = "", upTo = 0) {
    const events = LEAD.slice(fed, n);
    fed = Math.max(fed, n);
    clock = LEAD[fed - 1].ts + 1;
    const last = LEAD[fed - 1];
    setFed(fed);
    for (const s of sockets) if (s.agent === "lead1") s.push(events, text ? stream(text, last.seq, upTo) : []);
  },
  open: (id: string) => openChat(id),
};

function openChat(id: string) {
  if (id === "dev2") clock = WORKER_BUSY[WORKER_BUSY.length - 1].ts + 12;
  setOpen(id);
}

function Row({ id, label, sub, active }: { id: string; label: string; sub: string; active: boolean }) {
  return (
    <button type="button" data-row={id} onClick={() => openChat(id)}
      className={`flex w-full flex-col items-start rounded-ctl px-3 py-2 text-left ${active ? "bg-canvas text-ink" : "text-ink-2"}`}>
      <span className="text-[13px] leading-[20px]">{label}</span>
      <span className="text-[12px] leading-[18px] text-ink-3">{sub}</span>
    </button>
  );
}

function Frame() {
  const [open, setOpenState] = useState("lead1");
  const [shown, setShown] = useState(0);
  setOpen = setOpenState;
  setFed = setShown;
  // The lead is working from the person's message until its turn ends.
  const busy = shown > 0 && LEAD[shown - 1].type !== "turn_end";
  useEffect(() => {
    void Promise.all([document.fonts.ready, styled]).then(() => {
      document.documentElement.dataset.ready = "1";
    });
  }, []);
  const a = AGENTS[open];
  const agent = open === "lead1" && busy ? { ...a.agent, status: "processing" } as AgentDTO : a.agent;
  const status = open === "lead1" && busy ? working : idle;
  return (
    <DaemonContext.Provider value={client}>
      <div id="shot" className="w-fit bg-canvas font-sans text-ink">
      {gif && (
        <div id="caption" className="flex h-[60px] items-center gap-3 border-b border-line-strong bg-canvas-2 px-6">
          <span id="caption-step" className="text-[14px] tabular-nums text-ink-3" />
          <span id="caption-text" className="text-[20px] font-medium leading-[28px] text-ink" />
        </div>
      )}
      <div id="frame" className={`flex bg-canvas font-sans text-ink ${styleClass}`} style={gif ? { width: 1000, height: 640 } : { width: 1440, height: 900 }}>
        <aside className={`flex ${gif ? "w-[190px]" : "w-[300px]"} shrink-0 flex-col gap-1 border-r border-line bg-canvas-2 p-3 pt-5`}>
          <Row id="lead1" label="brindle" sub="Add a farewell line" active={open === "lead1"} />
          {shown >= 3 && <Row id="dev2" label="developer" sub="feat/farewell" active={open === "dev2"} />}
        </aside>
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <Header agent={agent} name={a.name} model={a.model} status={status} since="0s">
            <button type="button" className={button}>Pause</button>
            <button type="button" className="px-1 text-ink-3" aria-label="More actions">⋯</button>
          </Header>
          <div className="flex min-h-0 flex-1 flex-col gap-3 p-s2">
            <ProviderSurface key={open} repo="/ledger" root={open} agent={agent} alive sessionStatus={null} recovery={recovery} name={a.name} where={a.where} />
            <div className="mx-auto w-full max-w-[736px]">
              <ChatBox key={open} client={nativeChat(client)} agentId={open} busy={open === "lead1" && busy} queue={[]} recipient={a.name} agent={a.name} asking={false} onStop={async () => {}} native />
            </div>
          </div>
        </div>
      </div>
      </div>
    </DaemonContext.Provider>
  );
}

createRoot(document.getElementById("root")!).render(<Frame />);
