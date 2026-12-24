/* Dev-only Today preview with Suggested topics over demo data. ?theme=light|dark */

import { createRoot } from "react-dom/client";
import type { MediaTopicsDTO } from "../src/api/schema";
import { THEME_KEY, applyTheme } from "../src/components/ThemeToggle";
import { MediaSidebar } from "../src/media/MediaSidebar";
import { TODAY } from "../src/media/fixtures";
import { SuggestedTopics } from "../src/media/topics/SuggestedTopics";
import { TodayView } from "../src/media/TodayView";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
const theme = params.get("theme") === "light" ? "light" : "dark";
localStorage.setItem(THEME_KEY, theme);
applyTheme(theme);
const TOPICS: MediaTopicsDTO = {
  suggestions: [
    { id: "s1", topicId: "t1", title: "How we roast in small batches", kind: "evergreen", reason: "Matches your industry and your last three posts.", score: 0.91,
      choices: { platform: "linkedin", format: "image", weekday: 1, hour: 9, length: 180, hashtagCount: 1, mentionCount: 0, tone: null } },
    { id: "s2", topicId: "t2", title: "Winter Blend is back on Thursday", kind: "trending", reason: "Your own release, and two news sources are covering seasonal coffee.", score: 0.84,
      choices: { platform: "x", format: "thread", weekday: 3, hour: 9, length: 240, hashtagCount: 1, mentionCount: 0, tone: null } },
    { id: "s3", topicId: "t3", title: "Why we skip the dark roast in summer", kind: "evergreen", reason: "Posted about a year ago and worth repeating.", score: 0.72,
      choices: { platform: "bluesky", format: "text", weekday: 4, hour: 14, length: 120, hashtagCount: 0, mentionCount: 0, tone: null } },
  ],
};

createRoot(document.getElementById("root")!).render(
  <div data-media className="flex h-screen w-screen bg-canvas text-ink">
    <MediaSidebar view="today" onView={() => {}} onDev={() => {}} />
    <main className="relative flex min-h-0 min-w-0 flex-1">
      <TodayView data={TODAY} onReview={() => {}} onOpen={() => {}} suggestedTopics={<SuggestedTopics {...TOPICS} onDecide={async () => {}} />} />
    </main>
  </div>,
);
document.documentElement.setAttribute("data-ready", "1");
