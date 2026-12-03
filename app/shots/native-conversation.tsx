/* Dev only: the drawn session view's conversation (screens/Session/Native) on the
   fixture event logs, beside where the sidebar and the header go, to compare with
   the round-3 design's renders (native-view-r3). ?theme=light|dark&f=waiting|working|error|stopped|long */

import { useEffect } from "react";
import { createRoot } from "react-dom/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { Conversation } from "../src/screens/Session/Native/Conversation";
import { FAILED, LONG, STOPPED, WAITING, WORKING } from "../src/screens/Session/Native/fixtures";
import { build } from "../src/screens/Session/Native/turns";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");
const scene = params.get("f") ?? "waiting";
const LOGS = { waiting: WAITING, working: WORKING, error: FAILED, stopped: STOPPED, long: LONG } as const;
const events = LOGS[scene as keyof typeof LOGS] ?? WAITING;
const last = events[events.length - 1].ts;

function Frame() {
  useEffect(() => {
    // The working scene opens its first edit, as the design's does, to show the diff.
    if (scene === "working") Array.from(document.querySelectorAll<HTMLButtonElement>("[data-testid=step] button")).find((b) => b.textContent?.includes("+2"))?.click();
    void document.fonts.ready.then(() => {
      document.documentElement.dataset.ready = "1";
    });
  }, []);
  return (
    <div id="frame" className="flex bg-canvas font-sans text-ink" style={{ width: 1440, height: 1800 }}>
      <aside className="w-[352px] shrink-0 border-r border-line bg-canvas-2" />
      <div className="flex min-h-0 min-w-0 flex-1 flex-col">
        <header className="flex h-12 shrink-0 items-center border-b border-line px-6 text-[13px] text-ink-3">header (another worker's)</header>
        <Conversation
          conversation={build(events)}
          agent={scene === "long" ? "brindle" : "developer"}
          where="ledger · fix/rollup-rounding"
          now={last + 12}
          permission={{ always: "git push origin *", answer: async () => ({}) }}
          resending={scene === "error" ? { route: "Vertex europe-west4", status: 429, attempt: 3, of: 5, inSeconds: 12 } : null}
          onResendNow={() => {}}
          onTryAgain={() => {}}
        />
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Frame />);
