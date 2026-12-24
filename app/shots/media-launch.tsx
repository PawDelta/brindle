/* Dev-only render of Media's Launches and Results views (shots/media-launch-shots.mjs): Media's own sidebar
   beside the view, over their fixtures and the app's tokens, as the app lays them out.
   ?theme=light|dark  &view=launches|receipts|digest  &w=narrow */

import { createRoot } from "react-dom/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { MediaSidebar } from "../src/media/MediaSidebar";
import { RESULTS } from "../src/media/launch/fixtures";
import { useFixtureLaunch, useFixtureResults } from "../src/media/launch/fixtureState";
import { LaunchView } from "../src/media/launch/LaunchView";
import { ResultsView } from "../src/media/launch/ResultsView";
import type { MediaView } from "../src/routes";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");
const view = params.get("view") ?? "launches";
const nav: MediaView = view === "launches" ? "launches" : "sent";

function Page() {
  const launch = useFixtureLaunch(() => new Date(2026, 11, 17, 10, 5).getTime());
  const results = useFixtureResults();
  return (
    <div className="flex h-screen bg-canvas text-ink">
      <MediaSidebar view={nav} onView={() => {}} onDev={() => {}} onSettings={() => {}} />
      <main data-media className="flex min-h-0 min-w-0 flex-1">
        {view === "launches" && <LaunchView {...launch} />}
        {view !== "launches" && <ResultsView data={RESULTS} {...results} initial={view === "digest" ? "digest" : "receipts"} />}
      </main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Page />);
document.fonts.ready.then(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = "1"; }));
