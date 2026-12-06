/* Dev only: the drawn session view (screens/Session/Native) as a session opens it: the
   header, ProviderSurface's native branch following the fixture event logs over a fake
   events socket, and the message box, beside where the sidebar goes, to compare with the
   round-3 design's renders (native-view-r3). ?theme=light|dark&f=waiting|working|error|stopped|long|lead|leadworking|busy|worker|story
   &notes=cards|line|turn|chip picks how brindle's notes to a lead are condensed (Native/notes.ts), a design option. */

import { useEffect } from "react";
import { createRoot } from "react-dom/client";
import type { DaemonClient } from "../src/api/client";
import { DaemonContext } from "../src/api/context";
import type { AgentDTO } from "../src/api/schema";
import { applyTheme } from "../src/components/ThemeToggle";
import { button } from "../src/components/ui";
import type { CliStatus } from "../src/store/overview";
import { ChatBox } from "../src/screens/Session/Chat/ChatBox";
import { nativeChat } from "../src/screens/Session/Native/chat";
import type { NativeEvent } from "../src/screens/Session/Native/events";
import { BUSY, FAILED, LEAD, LONG, STOPPED, WAITING, WORKER_BUSY, WORKING } from "../src/screens/Session/Native/fixtures";
import { Header } from "../src/screens/Session/Native/Header";
import { setNoteStyle, type NoteStyle } from "../src/screens/Session/Native/notes";
import { ProviderSurface } from "../src/screens/Session/ProviderSurface";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");
const scene = params.get("f") ?? "waiting";

const failing = FAILED[FAILED.length - 1];
// The error scene: brindle is resending the request after a 429, as the loop records it.
const RESENDING: NativeEvent[] = [...FAILED, { v: 1, seq: failing.seq + 1, ts: failing.ts + 1, type: "backoff", attempt: 3, of: 5, wait_seconds: 13, reason: "HTTP 429", id: "resend-shot" }];
// The lead scene while its worker is still out: up to brindle's "started" note and the lead's "Noted."
const LEAD_WORKING = LEAD.slice(0, LEAD.findIndex((e) => e.type === "turn_start" && /reported on branch/.test(e.content)));
// busy: a lead with all of brindle's behind-the-scenes traffic; worker: a worker's chat with its task, a review round and the verdict.
const LOGS = { waiting: WAITING, working: WORKING, error: RESENDING, stopped: STOPPED, long: LONG, lead: LEAD, leadworking: LEAD_WORKING, busy: BUSY, worker: WORKER_BUSY } as const;
const NOTES: NoteStyle[] = ["cards", "line", "turn", "chip"];
setNoteStyle(NOTES.find((n) => n === params.get("notes")) ?? "cards");
const events: NativeEvent[] = LOGS[scene as keyof typeof LOGS] ?? WAITING;
const last = events[events.length - 1].ts;
// The fixtures' own clock: a running call's time and the resend's countdown read from it.
Date.now = () => (last + 12) * 1000;

/* What each scene's header says: the route, the meter, the state. */
const SCENE: Record<string, { agent: Partial<AgentDTO>; model: string; status: CliStatus; since: string; name: string }> = {
  waiting: { name: "developer", model: "Claude Sonnet 5.5", agent: { status: "waiting", route: "Bedrock us-east-1", local: false, tokens_total: 48_200, cost_usd: 0.31 }, status: { glyph: "◆", label: "Waiting on you", style: "alert", needs: true }, since: "38s" },
  working: { name: "developer", model: "GPT-6.1 Terra", agent: { status: "processing", route: "OpenAI API", local: false, tokens_total: 61_400, cost_usd: 0.12 }, status: { glyph: "●", label: "Working", style: "busy", needs: false }, since: "1m 12s" },
  error: { name: "developer", model: "Claude Sonnet 5.5", agent: { status: "processing", route: "Vertex europe-west4", local: false, tokens_total: 22_900, cost_usd: 0.09 }, status: { glyph: "●", label: "Resending", style: "busy", needs: false }, since: "attempt 3 of 5" },
  stopped: { name: "developer", model: "Qwen3 Coder", agent: { status: "failed", route: "Ollama", local: true, tokens_total: 31_800, cost_usd: 0 }, status: { glyph: "◆", label: "Needs you", style: "bad", needs: true }, since: "endpoint error" },
  long: { name: "brindle", model: "Claude Opus 5.5", agent: { status: "processing", route: "Anthropic API", local: false, tokens_total: 1_310_000, cost_usd: 12.4 }, status: { glyph: "●", label: "Working", style: "busy", needs: false }, since: "48s" },
  lead: { name: "brindle", model: "Claude Sonnet 5.5", agent: { status: "idle", route: "Anthropic API", local: false, tokens_total: 7_700, cost_usd: 0.03 }, status: { glyph: "○", label: "idle", style: "ok", needs: false }, since: "0s" },
};
SCENE.leadworking = SCENE.busy = SCENE.lead;
// A worker: started by its lead (parent_id), so its chat is drawn as a worker's.
SCENE.worker = { name: "developer", model: "Claude Sonnet 5.5", agent: { status: "idle", route: "Anthropic API", local: false, tokens_total: 18_300, cost_usd: 0.07, parent_id: "lead1" }, status: { glyph: "○", label: "idle", style: "ok", needs: false }, since: "0s" };
const s = SCENE[scene] ?? SCENE.waiting;
const agent = { id: "dev1", provider: "native", surface: "native", profile: "developer", window: "s:@2", ...s.agent } as AgentDTO;

/* The events socket: the follow's first frame (the token) is answered with the whole log. */
class FixtureSocket {
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onclose: ((ev: { code: number }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  constructor(readonly url: string) {
    queueMicrotask(() => this.onopen?.({}));
  }
  send() {
    this.onmessage?.({ data: JSON.stringify({ type: "agent_events", agent_id: agent.id, events, deltas: [] }) });
  }
  close() {}
}
(window as unknown as { WebSocket: unknown }).WebSocket = FixtureSocket;

const client = {
  token: "shot",
  eventsUrl: () => "ws://shots/v1/events",
  agent: async () => agent,
  answerNativePermission: async () => ({}),
  inboxAction: async () => ({}),
  resendNative: async () => ({ delivered: true }),
  attach: async () => ({ paths: [], text: "" }),
  message: async () => ({}),
} as unknown as DaemonClient;
const recovery = { resume: async () => {}, busy: false, notice: null, preflight: null, setPreflight() {}, attempt: 0 };

function Frame() {
  useEffect(() => {
    // The working scene opens its first edit, as the design's does, to show the diff.
    const opened = () => Array.from(document.querySelectorAll<HTMLButtonElement>("[data-testid=step] button")).find((b) => b.textContent?.includes("+2"));
    void document.fonts.ready.then(async () => {
      if (scene === "working") {
        while (!opened()) await new Promise(requestAnimationFrame);
        opened()!.click();
      }
      while (!document.querySelector("[data-testid=turn]")) await new Promise(requestAnimationFrame);
      document.documentElement.dataset.ready = "1";
    });
  }, []);
  const busy = agent.status === "processing" || agent.status === "waiting";
  return (
    <DaemonContext.Provider value={client}>
      <div id="frame" className="flex bg-canvas font-sans text-ink" style={{ width: 1440, height: 960 }}>
        <aside className="w-[352px] shrink-0 border-r border-line bg-canvas-2" />
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          <Header agent={agent} name={s.name} model={s.model} status={s.status} since={s.since}>
            <button type="button" className={button}>{scene === "stopped" ? "Continue" : "Pause"}</button>
            <button type="button" className="px-1 text-ink-3" aria-label="More actions">⋯</button>
          </Header>
          <div className="flex min-h-0 flex-1 flex-col gap-3 p-s2">
            <ProviderSurface repo="/ledger" root="dev1" agent={agent} alive sessionStatus={null} recovery={recovery} name={s.name} where="ledger · fix/rollup-rounding" />
            {scene !== "stopped" && (
              <div className="mx-auto w-full max-w-[736px]">
                <ChatBox client={nativeChat(client)} agentId="dev1" busy={busy} queue={[]} recipient={s.name} agent={s.name} asking={agent.status === "waiting"} onStop={async () => {}} native />
              </div>
            )}
          </div>
        </div>
      </div>
    </DaemonContext.Provider>
  );
}

// story: the tidy-notes story (native-story.tsx), played step by step by native-story-capture.mjs;
// it sets up its own socket and clock over this page's.
if (scene === "story") void import("./native-story");
else createRoot(document.getElementById("root")!).render(<Frame />);
