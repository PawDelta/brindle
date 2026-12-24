/* Dev-only (shots/media-audit-shots.mjs): the whole app with Media switched on over the fake engine, so every Media
   page and state is drawn through the real connected screens.
     ?theme=light|dark  &screen=media|settings|account|inbox  &view=today|calendar|...  &item=
     &data=full|empty|loading|error   (error and loading hold back every Media read)
     &launchOffer=1   (show Media's launch offer on Today) */

import { createRoot } from "react-dom/client";
import { DEMO_MEDIA_WORKSPACE, demoMediaReview, seedDemoEmail } from "../demo/mediaEmail";
import { seedDemoLaunches } from "../demo/mediaLaunches";
import App from "../src/App";
import { PtyViewsProvider } from "../src/api/ptyView";
import { markOnboarded } from "../src/api/providers";
import { THEME_KEY, applyTheme } from "../src/components/ThemeToggle";
import { calendarFixture } from "../src/media/calendar/fixtures";
import { RESULTS } from "../src/media/launch/fixtures";
import { AUTOMATION, OFFER, OUTREACH } from "../src/media/outreach/fixtures";
import { PAUSES } from "../src/media/setup/fixtures";
import type { Route } from "../src/routes";
import { createAppStore } from "../src/store/store";
import { startSync } from "../src/store/sync";
import { FakeDaemon } from "../src/test/fakeDaemon";
import { data as appData } from "./fixtures";
import "../src/styles.css";

const params = new URLSearchParams(location.search);
const theme = params.get("theme") === "light" ? "light" : "dark";
const mode = params.get("data") ?? "full";
const view = params.get("view") ?? "today";
localStorage.setItem(THEME_KEY, theme);
localStorage.setItem("brindle.media.on", "1");
applyTheme(theme);
markOnboarded();

const daemon = new FakeDaemon(structuredClone(appData));
daemon.mediaOn = true;
daemon.mediaNetworks = Object.fromEntries(["x", "bluesky", "linkedin"].map((id) => [id, { need: "optional", kinds: ["image"], maxItems: 4 }]));
daemon.mediaAsk = (text) => text.replace("Dark chocolate,", "Think dark chocolate,");

const numbered = <T extends { draft?: object }>(item: T): T => (item.draft ? { ...item, draft: { ...item.draft, revision: 1 } } : item);
seedDemoEmail(daemon, mode === "full");

if (mode === "full") {
  daemon.mediaReviewData = demoMediaReview();
  daemon.mediaCalendar = calendarFixture();
  daemon.mediaOutreach = { ...OUTREACH, replies: OUTREACH.replies.map(numbered), leads: OUTREACH.leads.map(numbered), prospects: OUTREACH.prospects.map(numbered) };
  daemon.mediaAutomation = { ...AUTOMATION, offers: [OFFER] };
  seedDemoLaunches(daemon, params.has("launchOffer"));
  daemon.mediaResults = {
    receipts: { ...RESULTS.receipts, sends: RESULTS.receipts.sends.map((s) => ({ ...s, draftId: s.id, dryRun: false })) },
    digest: { ...RESULTS.digest!, week: "2026-W50", read: false, decision: null },
  };
  daemon.mediaPauses = { a6: PAUSES.a6 };
} else if (mode === "empty") {
  daemon.mediaNoAccounts = view !== "today" && view !== "calendar" && view !== "drafts";
  daemon.mediaToday = { ...daemon.mediaToday, posts: [], replies: [], events: [], sentToday: 0, issues: [], quietUntil: "" };
  daemon.mediaCalendar = { ...daemon.mediaCalendar, posts: [] };
  daemon.mediaInsights = { ...daemon.mediaInsights, bestTime: null, networks: [], ideas: [], ideasDidWell: 0, ideasJudged: 0, notes: [], weeks: [], weeksAbove: 0 };
}

const client = daemon.client();
if (mode === "empty") {
  const sources = client.mediaSources.bind(client);
  Object.assign(client, { mediaSources: async () => ({ ...(await sources()), sources: [] }) });
}
if (mode === "full") {
  Object.assign(client, {
    mediaMissed: async () => ({
      report: {
        id: "m1", start: "2026-12-13T22:00:00", end: "2026-12-14T07:30:00", canDraft: true, interested: false,
        events: [
          { kind: "launch", time: "23:10", line: "A café in Leeds posted about your Winter Blend" },
          { kind: "question", time: "02:40", line: "Someone asked whether the blend ships to Ireland" },
          { kind: "release", time: "06:05", line: "Your blog published “Winter Blend is back”" },
        ],
      },
    }),
    mediaTopics: async () => ({
      suggestions: [
        { id: "t1", topicId: "t1", kind: "trending", title: "Slow mornings at home", reason: "People are talking about it this week", score: 0.9, choices: { time: "10:30", platforms: ["x", "bluesky"], format: "text" } },
        { id: "t2", topicId: "t2", kind: "evergreen", title: "How to store beans", reason: "Your how-to posts do well", score: 0.7, choices: { time: "12:00", platforms: ["linkedin"], format: "image" } },
      ],
    }),
  });
}
/* Loading never answers; error always fails. The shell's own reads are left alone. */
if (mode === "loading" || mode === "error") {
  const hold = () => (mode === "loading" ? new Promise(() => {}) : Promise.reject(new Error("The engine didn't answer")));
  for (const name of ["mediaToday", "mediaAccounts", "mediaSources", "mediaSetup", "mediaTeam", "mediaCalendar", "mediaInsights", "mediaResults", "mediaLaunches", "mediaOutreach", "mediaAutomation", "mediaPause", "mediaReview", "mediaEmail", "mediaTopics", "mediaMissed"]) {
    Object.assign(client, { [name]: hold });
  }
}

const screen = params.get("screen") ?? "media";
const route = (screen === "media"
  ? { screen: "media", view: params.get("noview") ? undefined : view, item: params.get("item") ?? undefined }
  : { screen }) as Route;
const store = createAppStore();
const sync = startSync({ client, store, connect: daemon.connect });
createRoot(document.getElementById("root")!).render(
  <PtyViewsProvider value={daemon.ptyViews()}>
    <App store={store} client={client} refresh={sync.refresh} initialRoute={route}
      mediaWorkspaceName={mode === "full" ? DEMO_MEDIA_WORKSPACE : undefined} pickFolder={() => Promise.resolve("/home/sam/Notes")} />
  </PtyViewsProvider>,
);
void sync.idle().then(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = "1"; }));
