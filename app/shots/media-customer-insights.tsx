/* Dev-only render of Media's Insights page (shots/media-customer-insights-shots.mjs): the app's own sidebar and
   screen, on the made-up insights, to hold against the chosen mockups. ?theme=light|dark */

import { createRoot } from "react-dom/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { MediaScreen, MediaSidebar } from "../src/media";
import type { CalendarState } from "../src/media/calendar/state";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");

/* A read calendar, so the page is as it stands once a draft can be kept. Nothing here writes one. */
const calendar: CalendarState = {
  data: { today: "2026-12-16", now: "09:00", quiet: null, posts: [], accounts: [] },
  save: () => Promise.reject(new Error("a render writes nothing")),
  remove: async () => {},
};

createRoot(document.getElementById("root")!).render(
  <div className="flex h-screen bg-canvas text-ink">
    <MediaSidebar view="insights" onView={() => {}} onDev={() => {}} />
    <main className="flex min-h-0 min-w-0 flex-1">
      <MediaScreen enabled view="insights" calendar={calendar} />
    </main>
  </div>,
);
document.fonts.ready.then(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = "1"; }));
