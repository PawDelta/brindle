import { useEffect, useRef, useState, type ComponentType } from "react";
import type { DaemonClient } from "../api/client";
import { ProfileAvatar, ProfilePhotoSheet } from "../components/ProfilePhoto";
import type { MediaView } from "../routes";
import { ACCOUNTS, NAV_COUNTS, SOURCES, TODAY } from "./fixtures";
import { AtIcon, CalendarIcon, ChevronsUpDownIcon, LayersIcon, PenIcon, RepliesIcon, SearchGlyph, SettingsIcon, SparkleIcon, TodayNavIcon } from "./icons";
import { LAUNCH } from "./launch/fixtures";
import { LaunchNavIcon, ResultsNavIcon } from "./launch/icons";
import type { LaunchPost } from "./launch/model";
import { PersonFace, WorkspaceLogo } from "./parts";
import { isHandingFocusBack, useDismiss } from "./useDismiss";
import type { MediaAccount, SourcesData, TodayData } from "./types";
import "./palette.css";

/* Media's own sidebar: it stands in the app's place while Media is open. At the top the workspace (and the way
   back to the Dev sidebar), a search, then Today, Calendar, Drafts, Replies, Launches, Insights, Sources and Accounts, with
   Settings and the person at the foot. */

const NAV: { id: MediaView; label: string; icon: ComponentType<{ size?: number }>; count?: number }[] = [
  { id: "today", label: "Today", icon: TodayNavIcon, count: NAV_COUNTS.today },
  { id: "calendar", label: "Calendar", icon: CalendarIcon },
  { id: "drafts", label: "Drafts", icon: PenIcon },
  { id: "replies", label: "Replies", icon: RepliesIcon },
  { id: "launches", label: "Launches", icon: LaunchNavIcon },
  { id: "insights", label: "Insights", icon: ResultsNavIcon },
  { id: "sources", label: "Sources", icon: LayersIcon },
  { id: "accounts", label: "Accounts", icon: AtIcon },
];

const WORKSPACE = "Fernhill Coffee";
const PERSON = "Sam Ortiz";

/* What the search looks through: the engine's own, or the fixtures where there is no engine (the demo). */
interface Held {
  today: Pick<TodayData, "posts" | "replies">;
  sources: SourcesData["sources"];
  accounts: MediaAccount[];
  launches: Pick<LaunchPost, "id" | "title">[];
}
const DEMO: Held = { today: TODAY, sources: SOURCES.sources, accounts: ACCOUNTS, launches: LAUNCH.posts };

/* Each list is read on its own: one that can't be read leaves the others searchable. */
async function readHeld(client: DaemonClient): Promise<Held> {
  const [today, sources, accounts, made, held] = await Promise.all([
    client.mediaToday().catch(() => ({ posts: [], replies: [] })),
    client.mediaSources().then((d) => d.sources, () => []),
    client.mediaAccounts().then((d) => d.accounts, () => []),
    client.mediaLaunches().then((d) => d.launches.flatMap((launch) => [{ id: launch.id, title: launch.name }, ...launch.posts]), () => []),
    client.mediaHeldLaunches().then((d) => d.launches.flatMap((launch) => launch.posts), () => []),
  ]);
  return { today, sources, accounts, launches: [...new Map([...made, ...held].map((post) => [post.id, post])).values()] };
}

/* Search across what Media holds (posts, replies, sources, accounts); choosing a hit opens the view it lives in. */
function searchables({ today, sources, accounts, launches }: Held): { key: string; label: string; hint: string; view: MediaView; item: string }[] {
  return [
    ...today.posts.map((p) => ({ key: `post-${p.id}`, label: p.title, hint: "Post", view: "today" as const, item: p.id })),
    // replies are drawn on Today (their own view is still to come)
    ...today.replies.map((r) => ({ key: `reply-${r.id}`, label: r.title, hint: "Reply", view: "today" as const, item: r.id })),
    ...launches.map((p) => ({ key: `launch-${p.id}`, label: p.title, hint: "Launch post", view: "launches" as const, item: p.id })),
    ...sources.map((s) => ({ key: `source-${s.id}`, label: s.name, hint: "Source", view: "sources" as const, item: s.id })),
    ...accounts.map((a) => ({ key: `account-${a.id}`, label: a.name, hint: `Account · ${a.handle}`, view: "accounts" as const, item: a.id })),
  ];
}

function MediaSearch({ client, onView }: { client?: DaemonClient; onView(view: MediaView, item?: string): void }) {
  const [query, setQuery] = useState("");
  const [open, setOpen] = useState(false);
  const [loaded, setLoaded] = useState<{ client: DaemonClient; held: Held }>();
  const input = useRef<HTMLInputElement>(null);
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
        e.preventDefault();
        input.current?.focus();
        setOpen(true);     // a field that already has focus gets no focus event
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, []);
  const q = query.trim().toLowerCase();
  const searching = open && !!q;
  const root = useRef<HTMLDivElement>(null);
  useDismiss(searching, (how) => {
    if (how === "escape") setQuery("");
    setOpen(false);
  }, input, root);
  useEffect(() => {
    if (!client || !searching) return;
    let live = true;
    void readHeld(client).then((held) => { if (live) setLoaded({ client, held }); });
    return () => { live = false; };
  }, [client, searching]);
  const held = client ? (loaded?.client === client ? loaded.held : null) : DEMO;
  const hits = q && held ? searchables(held).filter((s) => s.label.toLowerCase().includes(q)).slice(0, 8) : [];
  const choose = (view: MediaView, item: string) => {
    onView(view, item);
    setQuery("");
    setOpen(false);
  };
  return (
    <div ref={root} className="relative px-1 pt-s2">
      <label className="flex items-center gap-2 rounded-[var(--m-r-sm)] bg-[var(--m-hover)] px-2 py-[5px] text-ink-3 focus-within:outline-2 focus-within:outline-[var(--m-focus)]">
        <SearchGlyph size={14} />
        <input
          ref={input}
          type="search"
          role="searchbox"
          aria-label="Search Media"
          placeholder="Search"
          value={query}
          onChange={(e) => {
            setQuery(e.target.value);
            setOpen(true);
          }}
          onClick={() => setOpen(true)}
          onFocus={() => { if (!isHandingFocusBack()) setOpen(true); }}
          onKeyDown={(e) => {
            if (e.key === "Escape") {
              setQuery("");
              setOpen(false);
            } else if (e.key === "Enter" && open && hits[0]) {
              e.preventDefault();
              choose(hits[0].view, hits[0].item);
            }
          }}
          data-ringed
          className="min-w-0 flex-1 bg-transparent text-ink placeholder:text-ink-3 focus:outline-none"
        />
        <kbd className="px-1 font-sans text-[11px] leading-4 text-ink-3">⌘K</kbd>
      </label>
      {open && q && held && (
        <ul role="listbox" aria-label="Search results" className="absolute inset-x-1 top-full z-10 mt-1 rounded-md border border-line-strong bg-canvas-2 p-1 shadow-[var(--m-shadow-float)]">
          {hits.length === 0 && <li className="px-2 py-1.5 text-ink-3">Nothing found.</li>}
          {hits.map((h) => (
            <li key={h.key} role="option" aria-selected="false">
              <button type="button" onClick={() => choose(h.view, h.item)} className="flex w-full flex-col rounded-md px-2 py-1.5 text-left hover:bg-surface-2">
                <span className="truncate text-ink">{h.label}</span>
                <span className="truncate text-xs text-ink-3">{h.hint}</span>
              </button>
            </li>
          ))}
        </ul>
      )}
    </div>
  );
}

/* Set up is in the list only while it is open (it is the first run, or Add account's page). A paused account's page
   belongs to Accounts, and Settings opens the Team page (whose own Settings link goes on to the app's settings). */
const SETUP_NAV = { id: "setup" as MediaView, label: "Set up", icon: SparkleIcon };

export function MediaSidebar({ client, workspaceName, view, draftCount, onView, onDev }: {
  client?: DaemonClient; workspaceName?: string; view: MediaView; draftCount?: number;
  onView(view: MediaView, item?: string): void; onDev(): void;
}) {
  const [switching, setSwitching] = useState(false);
  const [editing, setEditing] = useState(false);
  const [owner, setOwner] = useState<string>();
  const switcher = useRef<HTMLDivElement>(null);
  const profile = useRef<HTMLButtonElement>(null);
  useDismiss(switching, () => setSwitching(false), switcher);
  useEffect(() => {
    let live = true;
    client?.mediaTeam().then((team) => { if (live) setOwner(team.people.find((p) => p.role === "Owner")?.name); }, () => {});
    return () => { live = false; };
  }, [client]);
  const workspace = workspaceName ?? (client ? "Media" : WORKSPACE);
  const person = client ? (owner ?? "You") : PERSON;
  const nav: typeof NAV = view === "setup" ? [SETUP_NAV, ...NAV] : NAV;
  const current = view === "pause" ? "accounts" : view === "sent" ? "insights" : view;
  return (
    <aside data-media-root className="flex min-h-0 w-[232px] shrink-0 flex-col border-r border-line bg-canvas-2 px-s1 pb-s1 pt-s2 text-[13px] text-ink" aria-label="Media sidebar">
      <div ref={switcher} className="relative px-1">
        <button
          type="button"
          aria-haspopup="menu"
          aria-expanded={switching}
          onClick={() => setSwitching((o) => !o)}
          className="flex w-full items-center gap-2 rounded-md px-1 py-1 text-left hover:bg-surface-2"
        >
          <WorkspaceLogo size={24} initial={workspace[0]} />
          <span className="min-w-0 flex-1 truncate text-sm font-medium">{workspace}</span>
          <ChevronsUpDownIcon size={14} className="text-ink-3" />
        </button>
        {switching && (
          <div role="menu" aria-label="Switch workspace" className="absolute inset-x-1 top-full z-10 mt-1 rounded-md border border-line-strong bg-canvas-2 p-1 shadow-[var(--m-shadow-float)]">
            <button type="button" role="menuitemradio" aria-checked="true" onClick={() => setSwitching(false)} className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left hover:bg-surface-2">
              <WorkspaceLogo size={18} initial={workspace[0]} />
              {workspace}
            </button>
            <button type="button" role="menuitemradio" aria-checked="false" onClick={onDev} className="flex w-full items-center gap-2 rounded-md px-2 py-1.5 text-left text-ink-2 hover:bg-surface-2 hover:text-ink">
              <span aria-hidden className="grid size-[18px] place-items-center rounded-full bg-surface-2 text-[10px] font-semibold">d</span>
              Dev
            </button>
          </div>
        )}
      </div>
      <MediaSearch client={client} onView={onView} />
      <nav aria-label="Media" className="mt-s2 flex flex-col gap-0.5 px-1">
        {nav.map(({ id, label, icon: Icon, count: fixed }) => {
          const count = id === "drafts" ? draftCount : client ? undefined : fixed;
          return (
          <button
            key={id}
            type="button"
            aria-current={current === id ? "page" : undefined}
            onClick={() => onView(id)}
            className={`flex items-center gap-2.5 rounded-md px-2 py-[7px] text-left ${current === id ?"bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2/60 hover:text-ink"}`}
          >
            <Icon size={16} />
            <span className="flex-1">{label}</span>
            {count !== undefined && <span className="font-mono text-xs text-ink-3">{count}</span>}
          </button>
          );
        })}
      </nav>
      <span className="flex-1" />
      <div className="px-1">
        <button
          type="button"
          aria-current={view === "team" ? "page" : undefined}
          onClick={() => onView("team")}
          className={`flex w-full items-center gap-2.5 rounded-md px-2 py-[7px] text-left ${view === "team" ? "bg-surface-2 text-ink" : "text-ink-2 hover:bg-surface-2/60 hover:text-ink"}`}
        >
          <SettingsIcon size={16} />
          Settings
        </button>
      </div>
      <div className="mx-1 mt-s1 border-t border-line pt-s1">
        <button
          ref={profile}
          type="button"
          aria-label="Profile photo"
          title="Profile photo"
          data-testid="media-profile"
          disabled={!client}
          onClick={() => setEditing(true)}
          className="flex w-full items-center gap-2.5 rounded-md px-2 py-1 text-left hover:bg-surface-2/60"
        >
          <ProfileAvatar size={24} fallback={<PersonFace name={person} size={24} tone={0} />} />
          <span className="truncate text-ink-2">{person}</span>
        </button>
      </div>
      {editing && client && <ProfilePhotoSheet media client={client} onClose={() => { setEditing(false); profile.current?.focus(); }} />}
    </aside>
  );
}
