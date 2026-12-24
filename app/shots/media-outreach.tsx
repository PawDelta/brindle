/* Dev-only entry for shots/media-outreach-shots.mjs: Media's sidebar beside one of the Replies, Listening, Outreach and
   Automation views, over their fixtures, as the approved mockups draw them.
   ?scene=replies|replies-edit|listening|listening-send|outreach|automation|offer  ?theme=light|dark */

import { createRoot } from "react-dom/client";
import { THEME_KEY, applyTheme } from "../src/components/ThemeToggle";
import { PageHeader } from "../src/components/PageHeader";
import { MediaSidebar } from "../src/media/MediaSidebar";
import { AUTOMATION, OFFER, OUTREACH } from "../src/media/outreach/fixtures";
import { AutomationOfferCard } from "../src/media/outreach/AutomationOfferCard";
import { AutomationView } from "../src/media/outreach/AutomationView";
import { Tabs } from "../src/media/outreach/parts";
import { RepliesView } from "../src/media/outreach/RepliesView";
import { PAGE_HEAD } from "../src/media/parts";
import type { MediaView } from "../src/routes";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
const theme = params.get("theme") === "light" ? "light" : "dark";
localStorage.setItem(THEME_KEY, theme);
applyTheme(theme);
const scene = params.get("scene") ?? "replies";

/* The Inbox under its Media filter, for the offer card: the page's own chrome is the app's, only the card is Media's. */
function InboxMedia() {
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <div className="flex items-center gap-s3">
          <PageHeader title="Inbox" />
          <Tabs
            label="Inbox kinds"
            value="media"
            onChange={() => {}}
            tabs={[{ id: "all", label: "All", count: 7 }, { id: "questions", label: "Questions", count: 2 }, { id: "reviews", label: "Reviews", count: 2 }, { id: "media", label: "Media", count: 3 }]}
          />
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-10 pt-7">
        <div className="max-w-[1000px]">
          <AutomationOfferCard offer={OFFER} rules={AUTOMATION.rules.length} onAccept={() => {}} onDecline={() => {}} />
        </div>
      </div>
    </div>
  );
}

const view: MediaView = scene === "offer" ? "today" : "replies";

/* Settings › Automation, as the Settings tab draws it: Settings' own heading over the list, in its column. */
function SettingsAutomation() {
  return (
    <div className="mx-auto flex min-h-0 w-full max-w-[1000px] flex-col gap-s3 overflow-y-auto px-8 pb-s3 pt-7">
      <PageHeader title="Settings" lede="What Media may do without asking, each with its own switch." />
      <AutomationView data={AUTOMATION} />
    </div>
  );
}

function Scene() {
  switch (scene) {
    case "automation": return <SettingsAutomation />;
    case "offer": return <InboxMedia />;
    case "listening": case "listening-send": case "listening-folded": return <RepliesView data={OUTREACH} initial="listening" />;
    case "outreach": return <RepliesView data={OUTREACH} initial="outreach" />;
    default: return <RepliesView data={OUTREACH} />;
  }
}

createRoot(document.getElementById("root")!).render(
  <div data-media className="flex h-screen w-screen bg-canvas text-ink">
    <MediaSidebar view={view} onView={() => {}} onDev={() => {}} onSettings={() => {}} />
    <main className="relative flex min-h-0 min-w-0 flex-1">
      <Scene />
    </main>
  </div>,
);
document.documentElement.setAttribute("data-ready", "1");
