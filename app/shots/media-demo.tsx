/* Dev-only click-through of brindle Media (shots/media-demo-build.mjs builds it into one HTML file): Media's own
   sidebar and every view it lists, over fixture data and the app's tokens, opened straight on Today.
   Set up is reached through "Start over"; Settings through the sidebar's foot (Team, then its Settings link).
   ?theme=light|dark */

import { useCallback, useState } from "react";
import { createRoot } from "react-dom/client";
import { PageHeader } from "../src/components/PageHeader";
import { ANALYTICS } from "../src/media/insights/analyticsFixture";
import { calendarFixture } from "../src/media/calendar/fixtures";
import { useCalendar } from "../src/media/calendar/state";
import { composePost, previewText } from "../src/media/calendar/compose";
import type { CalendarData, CalendarDraftInput, CalPost } from "../src/media/calendar/types";
import type { DaemonClient } from "../src/api/client";
import { ThemeToggle, applyTheme } from "../src/components/ThemeToggle";
import { MEDIA_KEY, MediaScreen, MediaSetting, MediaSidebar } from "../src/media";
import { ACCOUNTS, SOURCES } from "../src/media/fixtures";
import { AUTOMATION, OFFER, OUTREACH } from "../src/media/outreach/fixtures";
import { AutomationView } from "../src/media/outreach/AutomationView";
import { MediaReplies } from "../src/media/outreach/RepliesView";
import type { Draft, OutreachData } from "../src/media/outreach/types";
import { PAGE_HEAD } from "../src/media/parts";
import { PAUSES, SETUP, TEAM, manualPause } from "../src/media/setup/fixtures";
import { PauseView } from "../src/media/setup/PauseView";
import { SetupView } from "../src/media/setup/SetupView";
import { TeamView, type TeamEdits } from "../src/media/setup/TeamView";
import type { PauseInfo, ResumeMode, TeamData } from "../src/media/setup/types";
import type { MediaAccount } from "../src/media/types";
import type { MediaView } from "../src/routes";
import "../src/styles.css";

try {
  localStorage.setItem(MEDIA_KEY, "1");
} catch {
  // No storage: the Media switch below simply shows Off.
}
const params = new URLSearchParams(location.search);
if (params.get("theme")) applyTheme(params.get("theme") === "light" ? "light" : "dark");

/* Calendar, Drafts, the post editor and Replies read and save through a client; this one keeps the fixtures in memory and
   saves the way the engine does (a draft's text from its notes, the opening line and any rewritten previews). A call those
   views make that is missing here crashes the demo (media-demo-check.mjs opens each of them). */
const calendarFixtureData: CalendarData = {
  ...calendarFixture(),
  accounts: ACCOUNTS.map(({ id, platform, handle, name, followers }) => ({ id, platform, handle, name, followers })),
};
let calendarPosts: CalPost[] = calendarFixtureData.posts;
let calendarSequence = 0;
/* The engine numbers every draft, and Replies approves or skips only a numbered one. */
const numbered = <T extends { draft?: Draft }>(item: T): T => (item.draft ? { ...item, draft: { ...item.draft, revision: 1 } } : item);
let outreach: OutreachData = { ...OUTREACH, replies: OUTREACH.replies.map(numbered), leads: OUTREACH.leads.map(numbered), prospects: OUTREACH.prospects.map(numbered) };
const demoClient = {
  /* No rules from an engine: the editor's built-in ones stand. */
  mediaNetworks: async () => ({ networks: {} }),
  mediaSources: async () => SOURCES,
  unpostedMediaItems: async () => ({
    items: ["Holiday gift boxes are in", "How we pick our beans", "Brewing with a French press"]
      .map((title, i) => ({ id: String(i + 1), sourceId: "blog", sourceName: "Blog", title, date: `${8 - i * 2} Dec`, reason: null })),
  }),
  /* A new post from a source gets a line about it; a change to a post keeps its first sentence. */
  askMediaComposer: async ({ text, request }: { text: string; request: string }) => ({
    text: request === "Write a short post about this"
      ? `New from Fernhill Coffee: ${text}`
      : (/^[\s\S]*?[.!?](?=\s)/.exec(text)?.[0] ?? text),
  }),
  mediaOutreach: async () => outreach,
  mediaAnalytics: async () => ANALYTICS,
  /* Approving, skipping or sending deals with the person in every tab. */
  decideMediaOutreachTarget: async (id: string): Promise<OutreachData> => {
    const open = (item: { id: string; target?: string }) => (item.target ?? item.id) !== id;
    outreach = { ...outreach, replies: outreach.replies.filter(open), leads: outreach.leads.filter(open), prospects: outreach.prospects.filter(open) };
    return outreach;
  },
  mediaCalendar: async (): Promise<CalendarData> => ({ ...calendarFixtureData, posts: calendarPosts }),
  saveMediaCalendarDraft: async (input: CalendarDraftInput, existing?: { id: string; revision: number }): Promise<CalPost> => {
    const id = existing?.id ?? `composition-${++calendarSequence}`;
    const before = calendarPosts.find((p) => p.id === id);
    const slots = input.slots.flatMap(({ accountId, dueAt }) => {
      const account = calendarFixtureData.accounts?.find((a) => a.id === accountId);
      return account ? [{ platform: account.platform, time: dueAt ? new Date(dueAt).toTimeString().slice(0, 5) : "" }] : [];
    });
    const generated = previewText(input.text, input.openings, input.opening, input.customOpening);
    const fallback = slots.map(({ platform }) => input.edits?.[platform] ?? generated).find((t) => t.trim())
      ?? (generated || Object.values(input.edits ?? {}).find((t) => t.trim()));
    const post: CalPost = {
      ...composePost(before, { ...input, link: input.link ?? "", fallback }, input.status, calendarFixtureData.today, id),
      kind: input.link ? "link" : "text", date: input.date, slots, revision: (before?.revision ?? 0) + 1, accountSlots: input.slots,
    };
    calendarPosts = [...calendarPosts.filter((p) => p.id !== id), post];
    return post;
  },
  deleteMediaCalendarDraft: async (id: string): Promise<{ removed: string }> => {
    calendarPosts = calendarPosts.filter((p) => p.id !== id);
    return { removed: id };
  },
} as unknown as DaemonClient;

type Page = MediaView | "settings";
/* The pages this demo draws itself: the engine serves them in the app, so Media's own screen has nothing to show for them. */
const OWN: Page[] = ["replies", "setup", "team", "pause", "settings"];

/* Team's edits, held here: the page shows what these answer, as it does with the engine's. */
function useTeam(): [TeamData, TeamEdits] {
  const [team, setTeam] = useState<TeamData>(TEAM);
  const edits: TeamEdits = {
    role: async (id, role) => {
      const next = { ...team, people: team.people.map((p) => (p.id === id ? { ...p, role } : p)) };
      setTeam(next);
      return next;
    },
    invite: async (email) => {
      const next = { ...team, people: [...team.people, { id: `p${team.people.length + 1}`, name: email, note: "", role: "Viewer" as const, pending: true, tone: 4 }] };
      setTeam(next);
      return next;
    },
    coverage: async (launchId, choice, personId) => {
      const next = { ...team, coverage: { launchId, choice, personId, eligible: true } };
      setTeam(next);
      return next;
    },
  };
  return [team, edits];
}

function PauseDemo({ accountId, accounts, pauses, setPauses, onOpen, onResumed }: {
  accountId: string;
  accounts: MediaAccount[];
  pauses: Record<string, PauseInfo>;
  setPauses(p: Record<string, PauseInfo>): void;
  onOpen(id: string): void;
  onResumed(id: string): void;
}) {
  const account = accounts.find((a) => a.id === accountId) ?? accounts[0];
  const pause = pauses[account.id];
  const [prefs, setPrefs] = useState<{ mode: ResumeMode; askAgain: boolean }>({ mode: "all", askAgain: true });
  const shown = accounts.map((a) => (pauses[a.id] ? { ...a, state: "paused" as const } : a.state === "paused" ? { ...a, state: "connected" as const } : a));
  return (
    <PauseView
      key={`${account.id}:${!!pause}`}
      account={shown.find((a) => a.id === account.id) ?? account}
      accounts={shown}
      pause={pause}
      prefs={prefs}
      failed={false}
      onResume={(mode, askAgain) => {
        setPrefs({ mode, askAgain });
        const { [account.id]: _gone, ...rest } = pauses;
        setPauses(rest);
        onResumed(account.id);
      }}
      onPause={() => setPauses({ ...pauses, [account.id]: manualPause(account.id, "Sam Ortiz") })}
      onPauseAll={() => {
        const all = { ...pauses };
        for (const a of accounts) if (a.state === "connected" && !a.person) all[a.id] = manualPause(a.id, "Sam Ortiz");
        setPauses(all);
      }}
      onOpen={onOpen}
    />
  );
}

/* The app's Settings, trimmed to what Media adds: General holds the Media switch and Automation's way in; Automation lists
   what Media may do without asking. */
function SettingsDemo({ tab, onTab }: { tab: "general" | "automation"; onTab(t: "general" | "automation"): void }) {
  const tabs: { id: "general" | "automation"; label: string }[] = [{ id: "general", label: "General" }, { id: "automation", label: "Automation" }];
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Settings" />
        <div role="tablist" aria-label="Settings" className="mt-s2 flex gap-s2 text-sm">
          {tabs.map((t) => (
            <button key={t.id} type="button" role="tab" aria-selected={tab === t.id} onClick={() => onTab(t.id)} className={`rounded-md px-2 py-1 ${tab === t.id ? "bg-surface-2 text-ink" : "text-ink-2 hover:text-ink"}`}>{t.label}</button>
          ))}
        </div>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto">
        {tab === "general" ? (
          <div className="mx-auto max-w-[760px] px-10 py-s4">
            <div className="rounded-card border border-line">
              <MediaSetting onAutomation={() => onTab("automation")} />
              <div className="flex items-center justify-between gap-s3 border-t border-line px-s2 py-s2">
                <span>Appearance</span>
                <ThemeToggle choices />
              </div>
            </div>
          </div>
        ) : (
          <AutomationView data={AUTOMATION} offer={OFFER} />
        )}
      </div>
    </div>
  );
}

function Demo() {
  const [page, setPage] = useState<Page>("today");
  const [item, setItem] = useState<string | undefined>();
  const [visit, setVisit] = useState(0);
  const [settingsTab, setSettingsTab] = useState<"general" | "automation">("general");
  const [pauses, setPauses] = useState<Record<string, PauseInfo>>(PAUSES);
  const [setupKey, setSetupKey] = useState(0);
  const [team, edits] = useTeam();
  const calendar = useCalendar(demoClient, true, visit);

  const go = useCallback((view: Page, id?: string) => {
    setPage(view);
    setItem(id);
    setVisit((v) => v + 1);
  }, []);
  const own = OWN.includes(page);
  const sidebar: MediaView = page === "settings" ? "team" : page;
  const paused = ACCOUNTS.find((a) => a.id === item) ?? ACCOUNTS.find((a) => a.state === "paused") ?? ACCOUNTS[0];

  return (
    <div className="flex h-screen flex-col bg-canvas text-ink">
      <div className="flex items-center justify-between gap-s2 border-b border-line bg-canvas-2 px-s2 py-1 text-xs text-ink-3">
        <span>brindle Media · demo</span>
        <ThemeToggle choices className="ml-auto" />
        <button type="button" onClick={() => { setSetupKey((k) => k + 1); go("setup"); }} className="rounded-md px-2 py-0.5 text-ink-2 underline underline-offset-2 hover:text-ink">Start over</button>
      </div>
      <div className="flex min-h-0 flex-1">
        <MediaSidebar
          view={sidebar}
          draftCount={calendar.data?.posts.filter((post) => post.status === "draft").length}
          onView={(view, id) => (view === "pause" ? go("pause", id) : go(view, id))}
          onDev={() => {}}
        />
        <main data-media data-media-root className="flex min-h-0 min-w-0 flex-1">
          {/* kept mounted, so what was done in the review is still there after a visit to Settings */}
          <div className={own ? "hidden" : "contents"}>
            <MediaScreen enabled calendar={calendar} view={own ? "today" : (page as MediaView)} item={item} visit={visit} onView={(v, id) => go(v, id)} />
          </div>
          {page === "replies" && <MediaReplies key={visit} client={demoClient} />}
          {page === "setup" && <SetupView key={setupKey} data={SETUP} onLater={() => go("today")} onFinish={async () => go("today")} />}
          {page === "team" && <TeamView data={team} edits={edits} onSettings={() => { setSettingsTab("general"); go("settings"); }} />}
          {page === "pause" && (
            <PauseDemo accountId={paused.id} accounts={ACCOUNTS} pauses={pauses} setPauses={setPauses} onOpen={(id) => go("pause", id)} onResumed={(id) => go("accounts", id)} />
          )}
          {page === "settings" && <SettingsDemo tab={settingsTab} onTab={setSettingsTab} />}
        </main>
      </div>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<Demo />);
document.fonts.ready.then(() => requestAnimationFrame(() => { document.documentElement.dataset.ready = "1"; }));
