/* Dev-only (shots/media-calendar-shots.mjs): Media's sidebar beside its Calendar or Drafts, over the fixtures,
   for comparing the views with the approved mockups. ?theme=light|dark  &view=calendar|drafts */

import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import { applyTheme } from "../src/components/ThemeToggle";
import { MediaScreen, MediaSidebar } from "../src/media";
import { calendarFixture } from "../src/media/calendar/fixtures";
import { useCalendar } from "../src/media/calendar/state";
import type { MediaView } from "../src/routes";
import { FakeDaemon } from "../src/test/fakeDaemon";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
applyTheme(params.get("theme") === "light" ? "light" : "dark");

const daemon = new FakeDaemon();
daemon.mediaOn = true;
daemon.mediaCalendar = calendarFixture();
/* &many: one post that went to seven networks, for the post-link renders */
if (params.has("many")) {
  const networks = ["x", "bluesky", "linkedin", "instagram", "facebook", "youtube", "tiktok"] as const;
  daemon.mediaCalendar.posts.push({
    id: "m7", date: "2026-12-14", title: "Winter Blend, everywhere", summary: "One post, seven networks.", text: "One post, seven networks.",
    kind: "image", status: "sent", stat: "8.2k views",
    slots: networks.map((platform) => ({ platform, time: "08:30", state: "sent" as const, url: `https://example.com/${platform}/1` })),
  });
}
const client = daemon.client();

function Shell() {
  const [view, setView] = useState<MediaView>((params.get("view") as MediaView) ?? "calendar");
  const calendar = useCalendar(client, true);
  useEffect(() => {
    if (calendar.data) document.documentElement.dataset.ready = "1";
  }, [calendar.data]);
  return (
    <div style={{ display: "flex", width: "100vw", height: "100vh" }} className="bg-canvas text-ink">
      <MediaSidebar view={view} draftCount={calendar.data?.posts.filter((post) => post.status === "draft").length} onView={setView} onDev={() => {}} />
      <main className="flex min-w-0 flex-1 flex-col"><MediaScreen enabled view={view} calendar={calendar} /></main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Shell />);
