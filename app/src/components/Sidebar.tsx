/* The sidebar: brindle's whole layer beside the provider's session, as a
   rail of places, the panel of the one picked, and a foot under both.
   In the rail, the logo; Inbox, the one place anything about attention
   shows in the sidebar (the Inbox page, in the main area, is where it is
   read and answered); Chat and Sessions, which show their list in the
   panel and the page last open there; and the Library. In Chat's panel, its
   channels and direct messages. In Sessions', New session; the selected
   session's context (SessionContext: its goal with milestones, progress
   and checks, and the one lifecycle that carries its PR step); a handle
   that drags the split between them (kept in localStorage); then every
   open session grouped by repo, each
   row its short goal and status word ("Done" once its goal is, or, with no
   goal, all in it is at rest; its model is in the tooltip), one mark for the whole
   session, its workers always listed under it, and a close ("✕", on hover or focus)
   that closes the session in one click, nothing asked, the row just
   going; its workers connected by tree lines in compact rows (the mockup's dot vocabulary
   for the CLI's statuses: branch at work, sap waiting, pass done, quiet
   idle, fail red), each "id · branch" with its state in plain words at the
   right, never a count or a needs-you mark; paused and failed sessions
   out of the list, into one collapsed "Paused · N" row at the foot of their
   repo's group (open per viewer, kept in localStorage; the selected paused
   session stays listed under it). Clicking a session opens its
   provider session on the supervisor; clicking an agent opens the session
   on that agent. Keys, as in the CLI: ↑ ↓ (or j k) move, Enter opens, ⌘1-9
   jump to a session, ⌘N starts one, ⌘L opens the Library. At the foot, the profile pill combines
   initials and usage and opens Account › Usage; the terminal switch and Settings sit
   beside it. Open, the Library takes the panel for its own navigation (LibraryRail), as
   Settings does (SettingsRail), each with "← Sessions". A narrow window has no panel: a place opens
   its list over the page. Updates live in the Inbox and Settings › About. There is no right-hand panel: this is
   where brindle's layer lives. The sidebar uses the app's selected-row tint
   and ink focus ring (styles.css .side-*). */

import { useCallback, useContext, useEffect, useId, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ComponentProps, type KeyboardEvent, type MouseEvent as ReactMouseEvent, type ReactNode, type RefObject } from "react";
import type { DaemonClient, ProviderUsage, Usage } from "../api/client";
import { connected } from "../api/providers";
import { useProviders } from "../store/providers";
import { DaemonContext } from "../api/context";
import { openExternal, type OpenUrl } from "../api/open";
import type { AgentDTO, Forecast, GoalDTO, SessionDTO, WorkspaceDTO } from "../api/schema";
import { inLibrary, inProfileRail, railPage, readLastSession, routeSession, settingsTab, visibleSettingsTab, type Route, type SessionRef } from "../routes";
import { BellOffIcon, GearIcon, InboxIcon } from "./icons";
import { ChatPlaceIcon, InboxPlaceIcon, LibraryPlaceIcon, NewSessionIcon, PausedBellIcon, PrivateLockIcon, SessionsPlaceIcon, SettingsToolIcon } from "./placeIcons";
import { StateMark, stateAppearance, type DotTone, type Mark, type StateAppearance } from "./StateMark";
import { FOOT_TOOL } from "./ui";
import { useMediaEnabled } from "../media/enabled";
import { useDismiss } from "../media/useDismiss";
import { LibraryRail, type LibraryCounts } from "./LibraryRail";
import { useLibraryFolders } from "./useLibraryFolders";
import { useLibraryDocs } from "./useLibraryDocs";
import { useLibraryChanges } from "../store/libraryReader";
import { docQueue, stageCounts } from "../screens/Library/libraryStages";
import { ProfilePhotoSheet } from "./ProfilePhoto";
import { AccountAvatar, SettingsRail } from "./SettingsRail";
import { pruneAside, pruneShown, seenKey } from "../screens/Inbox/items";
import { goalPhase, SessionGoal, useGoal } from "../screens/Session/GoalPanel";
import { useSessionPrivacy } from "../screens/Session/privacy";
import { UNKNOWN } from "../screens/Session/review";
import { agentIds, sessionTree, type AgentNode } from "../screens/Session/tree";
import { useContinue } from "../screens/Session/useContinue";
import { useRailWidth } from "../screens/Session/Visuals/ReviewRail";
import { sidebarWaitingCount, subscribeInboxAttention } from "../store/appUpdates";
import { cliStatus, formatAge, isFinished, isPaused, pausedNow, shownStatus, type CliStatus } from "../store/overview";
import { nowSeconds, planWindows, providerName, when, WARN } from "../screens/Account/usage";
import { useSessions } from "../store/sessions";
import { useUsage, weeklyReading, type WeeklyReading } from "../store/usage";
import { useAppState, useStore } from "../store/useStore";
import { accountTicket, type AppState } from "../store/store";
import { chatDraftKey, convMark } from "../store/chat";
import { chatListed, chatServed } from "../store/chatAccount";
import Logo from "./Logo";
import { BrindleAvatar } from "./BrindleAvatar";
import { PersonAvatar } from "./PersonAvatar";
import { ProductSwitch } from "./ProductSwitch";
import { Preflight } from "./Preflight";
import { NewMessage } from "../screens/Chat/NewMessage";
import { convTitle, useDirectPeople } from "../screens/Chat/sidebarPeople";
import { OutsideRow, OutsideSessions } from "../screens/Chat/OutsideSessions";
import { SessionContext } from "./SessionContext";
import { TerminalToggle, useTerminals } from "./TerminalPanel";

export interface SidebarProps {
  onBackFromSettings?(): void;
  /* The rail's Library button and ⌘L: opens the Library, or from it, goes back (the app's own;
     without one the button opens the Library and goes back as "← Sessions" does). */
  onToggleLibrary?(): void;
  /* What the open Library holds, for its navigation's counts. */
  libraryCounts?: LibraryCounts;
  route: Route;
  navigate(route: Route): void;
  /* Fetch the snapshot and inbox again (Sync.refresh), after a decision made here. */
  refresh?: () => Promise<void>;
  /* Opens a session's PR page in the system browser (the goal's PR open step). */
  openUrl?: OpenUrl;
}

/* The reset day only matters once the weekly window is close to full. */
const RESET_SHOWN_FROM = 80;

/* A provider's footer status, from the same read Agents uses: on track, running low (token saving is
   on for it: a forecast alone warns of nothing), a confirmed limit, or unknown (neutral). The words go
   with the colour. */
export type UsageStatus = "ok" | "warn" | "limit" | "unknown";
const STATUS_LABEL: Record<UsageStatus, string> = { ok: "On track", warn: "Running low", limit: "Limit reached", unknown: "Usage unknown" };
const STATUS_DOT: Record<UsageStatus, string> = { ok: "bg-pass", warn: "bg-ink", limit: "bg-fail", unknown: "bg-ink-3" };
const FORECAST_STATUS: Record<Forecast["state"], UsageStatus> = { on_track: "ok", shortfall: "ok", limited: "limit", unknown: "unknown" };
/* The footer's short name; the tooltip and accessible words keep the full one. */
const FOOTER_NAME: Record<string, string> = { antigravity: "Agy" };

interface ShownProvider {
  provider: string;
  /* % used of its weekly window; null while the provider has no reading yet. */
  used: number | null;
  resetsAt: number | null;
  /* When the forecast says the window runs out (a shortfall). */
  exhaustsAt: number | null;
  status: UsageStatus;
}

/* Antigravity reports one weekly window per model group ("<group> weekly"), which planWindows leaves out:
   its reading is the fullest of them. */
function groupedWeekly(provider: ProviderUsage): WeeklyReading | undefined {
  if (provider.provider !== "antigravity") return undefined;
  const weeklies = provider.known ? provider.windows.filter((w) => w.minutes === 10080) : [];
  if (weeklies.length === 0) return undefined;
  const fullest = weeklies.reduce((a, b) => (b.used > a.used ? b : a));
  return { provider: provider.provider, used: fullest.used, resetsAt: fullest.resets_at };
}

/* The footer button's accessible name, as the mock labels it: each provider's name, status and % used. */
const usageLabel = (shown: ShownProvider[]) => ["Open Account Usage", ...shown.map((s) => `${providerName(s.provider)} ${STATUS_LABEL[s.status]}${s.used != null ? `, ${Math.round(s.used)}% used` : ""}`)].join(". ");

/* The run-out of the window that governs the forecast (not an overage-buffered window that doesn't bind). */
function exhaustionOf(forecast?: Forecast): number | null {
  return forecast?.windows.find((w) => w.scope === forecast.governing_window)?.exhausts_at ?? null;
}

/* The forecast Agents reads (GET /routing's `forecast`) and the providers saving (`saving`),
   asked again whenever the usage is read. */
const NO_FORECAST: { forecasts: Forecast[]; saving: string[] } = { forecasts: [], saving: [] };

function useForecasts(repo: string | undefined, usage: Usage | null): typeof NO_FORECAST {
  const client = useContext(DaemonContext);
  const [read, setRead] = useState(NO_FORECAST);
  useEffect(() => {
    if (!client || !repo) return;
    let current = true;
    void client.routing(repo, { learned: false }).then(
      (routing) => { if (current) setRead({ forecasts: routing.forecast ?? [], saving: routing.saving ?? [] }); },
      // A failed read leaves no forecast, so the status goes neutral rather than keeping an old one.
      () => { if (current) setRead(NO_FORECAST); },
    );
    return () => { current = false; };
  }, [client, repo, usage]);
  return read;
}

/* Each click is its own request, so a second one with Account open scrolls back to Usage. */
let usageAsks = 0;
/* No reading is not a fault: a new user has none yet, and the first load may still be out.
   Only a failed load says "unavailable"; otherwise a neutral "Usage" opens the same page. */
/* Two providers, the open supervisor's first: each a status dot and its short name, the percentages in the
   tooltip. One provider keeps its reading as text. The element stays the same as the providers change. */
function UsageReading({ shown, warning, failed, checking }: { shown: ShownProvider[]; warning: boolean; failed: boolean; checking: boolean }) {
  const [reading] = shown;
  return (
    <span
      className={`hidden min-w-0 truncate text-[13px] tabular-nums @[200px]/foot:block ${warning && reading?.status === "limit" ? "text-fail" : reading ? "text-ink" : "text-ink-2"}`}
      data-testid="profile-usage"
      data-provider={reading?.provider}
      data-state={reading ? "reading" : checking ? "checking" : failed ? "failed" : "none"}
      data-warning={warning || undefined}
    >
      {shown.length > 1 ? (
        <span className="flex items-center gap-2">
          {shown.map((s) => (
            <span key={s.provider} className="flex items-center gap-1" data-testid="usage-provider" data-provider={s.provider} data-state={s.status}>
              <i className={`size-1.5 rounded-full ${STATUS_DOT[s.status]}`} aria-hidden="true" />
              {FOOTER_NAME[s.provider] ?? providerName(s.provider)}
            </span>
          ))}
        </span>
      ) : reading ? (
        <>
          <span>{providerName(reading.provider)}</span>
          {reading.used != null && <>{" "}{Math.round(reading.used)}%</>}
          {reading.used != null && reading.resetsAt != null && reading.used >= RESET_SHOWN_FROM && <> · {new Date(reading.resetsAt * 1000).toLocaleDateString("en-US", { weekday: "short" })}</>}
        </>
      ) : checking ? "Checking usage…" : failed ? "Usage unavailable" : "Usage"}
    </span>
  );
}

/* The sidebar's tooltip, shown while the button it is in is hovered or has keyboard focus. */
const TIP = "absolute z-20 w-max max-w-[260px] whitespace-normal rounded-md border border-line-strong bg-surface px-2.5 font-sans text-[12px] leading-[1.6] text-ink shadow-lg";

/* On hover or focus: each provider's full name, status, % used, projected run-out and reset. */
function UsageTip({ id, shown }: { id: string; shown: ShownProvider[] }) {
  const now = nowSeconds();
  return (
    <span role="tooltip" id={id} className={`${TIP} bottom-full left-0 mb-2 hidden py-2 group-hover:block group-focus-visible:block`} data-testid="usage-tip">
      {shown.map((s) => (
        <span key={s.provider} className="block" data-provider={s.provider}>
          <b className="font-semibold">{providerName(s.provider)}</b> · {STATUS_LABEL[s.status]}{s.used != null && <> · {Math.round(s.used)}% used</>}
          {s.status === "warn" && s.exhaustsAt != null && <> · May run out {when(s.exhaustsAt, now)}</>}
          {s.resetsAt != null && <> · Resets {when(s.resetsAt, now)}</>}
        </span>
      ))}
    </span>
  );
}

function AccountButton({ route, navigate, shown, warning, failed, checking }: Pick<SidebarProps, "route" | "navigate"> & { shown: ShownProvider[]; warning: boolean; failed: boolean; checking: boolean }) {
  const client = useContext(DaemonContext);
  const tipId = useId();
  const primary = shown[0];
  const store = useStore();
  const connection = useAppState((s) => s.connection);
  const account = useAppState((s) => s.account);
  useEffect(() => {
    let current = true;
    if (client && (connection === "open" || connection === "idle")) {
      const began = accountTicket();
      void client.account().then(
        (next) => {
          if (current) store.dispatch({ type: "account", account: next, began });
        },
        () => undefined,
      );
    }
    return () => { current = false; };
  }, [client, connection, store]);
  const name = account?.signed_in ? account.name?.trim() : "";
  const email = account?.signed_in ? account.email?.trim() : "";
  const [editing, setEditing] = useState(false);
  // The avatar is its own button laid over the reading's (a button can't hold one): it opens the photo's
  // sheet, the rest goes on to Usage.
  return (
    <>
      <span className="relative flex min-w-0">
        <button
          type="button"
          aria-label={usageLabel(shown)}
          aria-describedby={primary ? tipId : undefined}
          data-testid="profile-pill"
          data-walkthrough="profile"
          aria-current={settingsTab(route) ? "page" : undefined}
          title={primary ? undefined : account?.signed_in ? name || email || "Signed in" : "Sign in"}
          className="group relative flex h-9 min-w-0 items-center gap-2.5 rounded-md px-1 hover:bg-surface-2 focus-visible:outline-2 focus-visible:outline-ink"
          onClick={() => navigate({ screen: "account", section: "usage", ask: ++usageAsks })}
        >
          <AccountAvatar />
          {warning && <span aria-hidden="true" data-testid="usage-warning-dot" className="absolute left-[25px] top-[3px] size-2 rounded-full bg-ink ring-2 ring-canvas-2" />}
          <UsageReading shown={shown} warning={warning} failed={failed} checking={checking} />
          {primary && <UsageTip id={tipId} shown={shown} />}
        </button>
        <button type="button" aria-label="Profile photo" title="Profile photo" data-testid="profile-photo-button" className="absolute left-1 top-1/2 size-7 -translate-y-1/2 rounded-full focus-visible:outline-2 focus-visible:outline-ink" onClick={() => setEditing(true)} />
      </span>
      {editing && client && <ProfilePhotoSheet client={client} onClose={() => setEditing(false)} />}
    </>
  );
}

/* The foot's crossed-out bell, after the usage reading while notifications are paused (`pause_until` in the future). */
function PauseMarker() {
  const pausedUntil = useAppState((s) => s.chat.me?.pause_until ?? null);
  const [, rerender] = useState(0);
  useEffect(() => {
    if (!pausedUntil) return;
    const left = pausedUntil * 1000 - Date.now();
    if (left <= 0) return;
    // Nothing else re-renders an idle app at expiry, so the marker would stay: re-render then.
    const id = setTimeout(() => rerender((n) => n + 1), left + 50);
    return () => clearTimeout(id);
  }, [pausedUntil]);
  if (!pausedUntil || pausedUntil * 1000 <= Date.now()) return null;
  return (
    <span className="ml-1 inline-flex flex-none text-ink-3" data-paused role="img" title="Notifications are paused. Turn this off in Settings." aria-label="Notifications are paused">
      <PausedBellIcon />
    </span>
  );
}

/* The rail's places. Inbox and Library open their pages; Chat and Sessions show their list in the
   panel and open the page the person last had there. */
type Place = "inbox" | "chat" | "sessions" | "library";
type List = "chat" | "sessions";

/* The window's width under which the lists leave the page's side; styles.css folds `.side-panel` at the same one. */
const LISTS_FOLD = 860;

/* The place a route belongs to; null for Settings (none is on), undefined for a page that is no place's
   (a design, a link), which leaves the rail as it was. */
function placeOf(route: Route): Place | null | undefined {
  if (inProfileRail(route)) return null;
  if (inLibrary(route)) return "library";
  switch (route.screen) {
    case "inbox": return "inbox";
    case "chat": case "channels": case "chat-request": return "chat";
    case "session": case "new": return "sessions";
    default: return undefined;
  }
}

/* A count at a place's top right; the exact one is in the place's name. */
const capped = (n: number) => (n > 99 ? "99+" : String(n));

/* One place in the rail: its icon, and its name in a tooltip beside it. The tooltip comes with the pointer or the
   keyboard's focus, and a press sends it off the list that opens there: only a new arrival brings it back. */
function PlaceButton({ place, label, icon, on, unread = false, says, keys, mark, onClick, ...rest }: { place: Place; label: string; icon: ReactNode; on: boolean; unread?: boolean; says?: string; keys?: string; mark?: ReactNode } & Omit<ComponentProps<"button">, "type" | "onMouseEnter" | "onMouseLeave" | "onFocus" | "onBlur">) {
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const pressed = () => { setHovered(false); setFocused(false); };
  return (
    <button type="button" className="place" data-place={place} data-on={on || undefined} data-unread={unread || undefined} aria-label={says ? `${label}, ${says}` : label} {...rest}
      onClick={(e) => { pressed(); onClick?.(e); }} onMouseEnter={() => setHovered(true)} onMouseLeave={() => setHovered(false)}
      onFocus={(e) => setFocused(e.currentTarget.matches(":focus-visible"))} onBlur={() => setFocused(false)}>
      <span className="place-icon">{icon}</span>
      {mark}
      {/* The button's name already says it to a screen reader. */}
      {(hovered || focused) && <span className={`${TIP} left-full top-1/2 ml-2 -translate-y-1/2 py-1`} data-testid="place-tip" aria-hidden>{label}{says && ` · ${says}`}{keys && ` (${keys})`}</span>}
    </button>
  );
}

/* Team chat's place, while it has one: what its rows' marks add up to. */
function useChatPlace(): { shown: boolean; mentions: number; unread: boolean } {
  const shown = useAppState((s) => chatListed(s.chat));
  const order = useAppState((s) => s.chat.order);
  const convs = useAppState((s) => s.chat.convs);
  const marks = shown ? order.flatMap((c) => (convs[c] && convs[c].type !== "session" ? [convMark(convs[c])] : [])) : [];
  return { shown, mentions: marks.reduce((n, m) => n + m.count, 0), unread: marks.some((m) => m.state !== "none") };
}

/* The Library's place: a dot while designs wait on the person. Pressed again, or ⌘L, it goes back to
   where the person was. */
function LibraryPlace({ open, on, waiting, onToggle }: { open: boolean; on: boolean; waiting: number; onToggle(): void }) {
  const needs = waiting > 0 ? `${waiting} need${waiting === 1 ? "s" : ""} you` : undefined;
  return (
    <PlaceButton place="library" label="Library" icon={<LibraryPlaceIcon />} on={on} says={needs} aria-pressed={open}
      keys="⌘L" data-testid="library-button" onClick={onToggle}
      mark={needs && <span className="place-dot bg-sap" data-testid="library-dot" aria-hidden />} />
  );
}

function useInboxAttention<T>(select: (state: AppState) => T): T {
  const store = useStore();
  const subscribe = useCallback((listener: () => void) => subscribeInboxAttention(store, listener), [store]);
  return useSyncExternalStore(subscribe, () => select(store.getState()));
}

/* The first run's slim rail (no project yet, on New session): nothing to list,
   so the column narrows to the mark, the Inbox and Settings, and at its foot
   the terminal switch and the profile. The full sidebar comes back with the
   first project or practice run. */
const RAIL_BUTTON = "relative flex size-9 items-center justify-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink";

const needYou = (n: number) => `${n} ${n === 1 ? "item needs" : "items need"} you`;

function SlimRail({ route, navigate }: Pick<SidebarProps, "route" | "navigate">) {
  const total = useInboxAttention(sidebarWaitingCount);
  const terminals = useTerminals();
  const media = useMediaEnabled();
  return (
    <aside className="side flex w-16 shrink-0 flex-col items-center gap-[10px] border-r border-line bg-canvas-2 pb-3.5 pt-[18px]" aria-label="Sidebar" data-testid="slim-rail">
      {media ? <div className="mb-3"><ProductSwitch compact current="dev" onSwitch={() => navigate({ screen: "media" })} /></div>
        : <Logo mark className="mb-3 text-[18px]" onHome={() => navigate({ screen: "new" })} />}
      <button type="button" className={RAIL_BUTTON} aria-label={total > 0 ? `Inbox, ${needYou(total)}` : "Inbox"} title="Inbox" data-testid="inbox-link" data-walkthrough="inbox" onClick={() => navigate({ screen: "inbox" })}>
        <InboxIcon size={18} />
        {total > 0 && <span className="side-nb absolute -right-1 -top-1 scale-75">{total}</span>}
      </button>
      <button type="button" className={RAIL_BUTTON} aria-label="Settings" title="Settings" onClick={() => navigate({ screen: "settings" })}>
        <GearIcon size={18} />
      </button>
      <span className="flex-1" />
      {terminals && (
        <button
          type="button"
          className={`inline-flex h-[22px] items-center rounded-[var(--r)] border px-2 font-mono text-[11.5px] disabled:opacity-50 ${terminals.open ? "border-line-strong bg-here text-ink" : "border-line text-ink-2 hover:text-ink"}`}
          aria-label="Terminal"
          aria-pressed={terminals.open}
          disabled={!terminals.here}
          title="Show or hide the Terminal (⌃`)"
          onClick={terminals.toggle}
        >
          &gt;_
        </button>
      )}
      <button type="button" className="rounded-full focus-visible:outline-2 focus-visible:outline-ink" aria-label="Open Account › Usage" aria-current={settingsTab(route) ? "page" : undefined} data-testid="profile-pill" data-walkthrough="profile" onClick={() => navigate({ screen: "account", section: "usage", ask: ++usageAsks })}>
        <AccountAvatar />
      </button>
    </aside>
  );
}

/* Whether a key press came from a terminal, where Ctrl+L clears the screen. */
const inTerminal = (target: EventTarget | null) => target instanceof Element && target.closest(".xterm") !== null;
const onMac = () => typeof navigator !== "undefined" && /Mac|iPhone|iPad/.test(navigator.platform);

/* Show the cursor's ink ring while the list has keyboard focus. */
const CURSOR = "in-focus-visible:ring-1 in-focus-visible:ring-inset in-focus-visible:ring-ink";
const REPO_HEADING = "px-s1 pb-1 text-[10.5px] font-semibold uppercase tracking-[0.08em] text-ink-3";

/* The split: how tall the session's context may get (with less to show it is shorter), kept for next time. */
export const SPLIT_KEY = "brindle.sidebar.split";
const SPLIT_DEFAULT = 330;
const SPLIT_MIN = 120;
/* What the tree keeps below the context, at least. */
const SPLIT_RESERVE = 280;

export function readSplit(): number {
  try {
    const n = Number(localStorage.getItem(SPLIT_KEY));
    return Number.isFinite(n) && n >= SPLIT_MIN ? n : SPLIT_DEFAULT;
  } catch {
    return SPLIT_DEFAULT;
  }
}

function writeSplit(height: number): void {
  try {
    localStorage.setItem(SPLIT_KEY, String(Math.round(height)));
  } catch {
    // No storage: the split lasts for this window.
  }
}

/* The repos whose "Paused · N" row is open, kept for next time. Collapsed by default. */
export const PAUSED_KEY = "brindle.sidebar.pausedOpen";

export function readPausedOpen(): Set<string> {
  try {
    const v: unknown = JSON.parse(localStorage.getItem(PAUSED_KEY) ?? "[]");
    return new Set(Array.isArray(v) ? v.filter((x): x is string => typeof x === "string") : []);
  } catch {
    return new Set();
  }
}

function writePausedOpen(open: Set<string>): void {
  try {
    localStorage.setItem(PAUSED_KEY, JSON.stringify([...open]));
  } catch {
    // No storage: the row's state lasts for this window.
  }
}

const clampSplit = (h: number) => Math.max(SPLIT_MIN, Math.min(h, Math.max(SPLIT_MIN, (typeof window === "undefined" ? 900 : window.innerHeight) - SPLIT_RESERVE)));

/* The count of inbox items waiting on an agent, as a badge. */
export function NeedsYou({ count, className = "" }: { count: number; className?: string }) {
  if (count === 0) return null;
  return (
    <span className={`side-nb ${className}`} aria-label={needYou(count)} data-testid="needs-you">
      {count}
    </span>
  );
}

export { StateMark as Dot, type DotTone };

export function dotTone(status: CliStatus, agentStatus: string): DotTone {
  if (agentStatus === "paused") return "paused";
  if (status.style === "busy") return "work";
  if (status.style === "alert") return agentStatus === "failed" ? "fail" : "wait";
  if (status.style === "bad") return "fail";
  if (status.glyph === "✓") return "done";
  if (status.glyph === "‖") return "paused";
  return "idle";
}

/* The agent's state in plain words (C2b: the tree says what the agent is
   doing, never that it needs a person; that is the Inbox's): a worker
   stopped at a prompt or on a lapsed sign-in is "waiting", any other failure "stopped". */
export function plainLabel(status: CliStatus, agentStatus: string): string {
  if (status.style !== "alert") return status.label;
  if (agentStatus === "waiting") return "waiting";
  if (agentStatus === "failed") return "stopped";
  return status.label;
}

/* One row the keyboard can land on: a session or an agent, in reading order. */
interface RowRef {
  key: string;
  route: Route;
}

/* An agent's role in words: the session's root is its supervisor; any other
   takes the role the engine gives its profile (developer, reviewer, qa, ...),
   or, when the engine names none, the kind of work it was started for. */
export function roleOf(a: Pick<AgentDTO, "id" | "role" | "mode">, root: string): string {
  if (a.id === root) return "supervisor";
  return a.role ?? (a.mode === "review" ? "reviewer" : "developer");
}

/* The model an agent runs, as the engine names it ("Claude Opus"); nothing when it doesn't say. */
const modelOf = (a: { model_display?: string | null }): string => a.model_display ?? "";

/* The same in a worker's row, where the version matters more than the maker: "Claude Sonnet 5.6" → "Sonnet 5.6". */
const shortModel = (model: string): string => model.replace(/^Claude (?=\S)/, "");

/* A worker's job size in brindle's words: "heavy" → "Heavy". */
const sizeOf = (weight: string | null | undefined): string | null => (weight ? weight[0].toUpperCase() + weight.slice(1) : null);

/* The stage word and colour a row shares with the milestones view; none when at rest. */
type RowStage = "code" | "checks" | "review" | "done";
const STATE_BY_TONE: Record<DotTone, string> = {
  work: "working", wait: "waiting", fail: "stopped", done: "done", paused: "paused", idle: "idle",
};

function stageOf(tone: DotTone, a: { mode: string }, reviewState?: string | null): RowStage | null {
  if (tone === "done") return "done";
  if (tone === "paused" || tone === "fail" || tone === "wait") return null;
  if (a.mode === "review") return tone === "work" ? "review" : null;
  if (reviewState?.startsWith("reviewer")) return "review";
  if (reviewState?.startsWith("checks") || reviewState?.startsWith("waiting for checks")) return "checks";
  return tone === "work" ? "code" : null;
}

/* How an agent's row reads: its stage or state, the word for it, and its mark. */
function agentLook(a: AgentDTO, workspace: WorkspaceDTO, alive: boolean | undefined) {
  const status = cliStatus(a, workspace, alive);
  const shown = shownStatus(a);
  const tone = dotTone(status, shown);
  const stage = stageOf(tone, a, workspace.review_state);
  const word = stage ?? (tone === "paused" ? "paused" : plainLabel(status, shown));
  const state = stage ?? (a.status === "pending" && tone === "idle" ? "pending" : STATE_BY_TONE[tone]);
  return { status, word, state, appearance: stateAppearance(state) };
}

/* A session's one mark: the most pressing thing anywhere in it.
   What is done says nothing here, and a finished worker is no longer part of it. `says` is that in words. */
const PRESSING: Mark[] = ["needs", "stopped", "working"];

function sessionLook(word: string, tree: AgentNode | null, alive: Record<string, boolean>): { appearance: StateAppearance; says?: string } {
  const all = [{ worker: false, appearance: stateAppearance(word.toLowerCase()) }];
  const walk = ({ agent, workspace, children }: AgentNode) => {
    const worker = agent !== tree?.agent;
    if (!worker || !isFinished(agent, workspace)) all.push({ worker, appearance: agentLook(agent, workspace, alive[agent.id]).appearance });
    children.forEach(walk);
  };
  // Paused, or on its way back, its agents are stopped with it: that is no news.
  if (tree && word !== "Paused" && word !== "Resuming") walk(tree);
  for (const mark of PRESSING) {
    const found = all.find((one) => one.appearance.mark === mark);
    if (!found) continue;
    const who = found.worker ? "A worker" : "The supervisor";
    return { appearance: found.appearance, says: mark === "needs" ? `${who} needs you` : mark === "stopped" ? `${who} stopped` : found.worker ? "A worker is working" : word === "Idle" ? "Working" : word };
  }
  return { appearance: stateAppearance("idle") };
}

/* One agent in a session's tree, and its children under it: a dot, its role
   in words, its stage at the right. The tooltip carries id, role, profile,
   model, branch and milestone. Double-clicked, it copies its info. */
function AgentRow({ node, route, navigate, repo, root, cursor, setCursor }: { node: AgentNode; repo: string; root: string; cursor: string | null; setCursor(key: string): void } & Pick<SidebarProps, "route" | "navigate">) {
  const a = node.agent;
  const alive = useAppState((s) => s.alive[a.id]);
  const active = route.screen === "session" && route.root === root && (route.agent ?? root) === a.id;
  const { status, word, state, appearance } = agentLook(a, node.workspace, alive);
  const key = `agent:${a.id}`;
  const role = roleOf(a, root);
  const isBrindle = role === "supervisor";
  const name = isBrindle ? "brindle" : role;
  // Every row leads with its role; a worker's job size lives in the title and on data-size, not the label.
  const size = a.id === root ? null : sizeOf(a.weight);
  const model = modelOf(a);
  const info = [`id: ${a.id}`, `role: ${role}`, `profile: ${a.profile}`, `branch: ${node.workspace.branch}`, `milestone: ${a.milestone ?? ""}`].join("\n");
  return (
    <li className="session-tree-node">
      <SessionGoal
        text={info}
        noun="Session info"
        enterCopies={false}
        current={active ? "page" : undefined}
        treeAgent={a.id}
        row={key}
        title={`${a.id} · ${status.glyph} ${status.label} · ${name} · ${a.profile} · ${a.model || model || "no model"} · ${node.workspace.branch}${size ? ` · job size: ${a.weight}` : ""}${a.milestone ? ` · milestone: ${a.milestone}` : ""} (double-click to copy its info)`}
        className={`flex w-full items-center gap-s1 rounded-r-md py-[3px] pr-s1 text-left ${active || cursor === key ? "bg-here" : "hover:bg-surface"} ${cursor === key ? CURSOR : ""}`}
        onOpen={() => {
          setCursor(key);
          navigate({ screen: "session", root, repo, agent: a.id });
        }}
      >
        <StateMark {...appearance} label={appearance.mark === "none" ? undefined : word} />
        {isBrindle && <BrindleAvatar small />}
        <span className="min-w-0 flex-1 truncate text-xs text-ink">
          <span className="text-ink-2" data-testid="agent-role" data-role={role} data-size={size ? a.weight! : undefined} data-model-name={model || undefined}>
            {name}
            {model && <span>{` · ${shortModel(model)}`}</span>}
          </span>
        </span>
        {/* A state in a word is whole; one in a sentence ends at half the row, and the name keeps the rest. */}
        <span className={`max-w-[50%] shrink-0 truncate text-[11px] ${appearance.wordClass}`} data-testid="agent-status" data-state={state}>
          {word}
        </span>
      </SessionGoal>
      {node.children.length > 0 && (
        <ul className="session-tree">
          {node.children.map((child) => (
            <AgentRow key={child.agent.id} node={child} route={route} navigate={navigate} repo={repo} root={root} cursor={cursor} setCursor={setCursor} />
          ))}
        </ul>
      )}
    </li>
  );
}

/* Closes a session row's session (POST /sessions/{root}/close), one click
   and nothing asked: the row goes, its branches stay. */
type CloseRow = (root: string) => void;

/* Every session row's close, at its right: a "✕" shown on hover or keyboard
   focus. An open session's has its own room at the row's end; a paused one's
   is under its Resume (.row-close in styles.css). Closed from the keyboard,
   focus goes back to the list. */
function RowClose({ root, onClose, list }: { root: string; onClose: CloseRow; list: RefObject<HTMLElement | null> }) {
  return (
    <button
      type="button"
      className="row-close w-[18px] shrink-0 rounded-sm text-center text-[12px] leading-none text-ink-3 opacity-0 hover:text-ink focus-visible:opacity-100 group-hover:opacity-100"
      aria-label={`Close session ${root}`}
      title="Close the session: it stops and leaves the list; its branches stay"
      data-testid={`session-close-${root}`}
      onClick={(e) => {
        if (e.currentTarget === document.activeElement) list.current?.focus();
        onClose(root);
      }}
    >
      ✕
    </button>
  );
}

/* What an agent at rest is: through with its turn, stopped, or gone. */
const AT_REST = new Set(["idle", "done", "paused", "exited"]);

const busy = (status: string) => status === "processing" || status === "starting";

function sessionWorking(session: SessionDTO, agents: AgentDTO[], alive: Record<string, boolean>) {
  return (alive[session.id] !== false && busy(session.status))
    || agents.some((a) => alive[a.id] !== false && busy(a.status));
}

/* A row's session's goal (GET /goal): undefined while unknown, null when it has none. */
function useRowGoal(repo: string, root: string) {
  return useGoal(useContext(DaemonContext), repo, root, useStore());
}

/* The goal is reached: Done, whatever the session's process is doing (live or paused). */
const goalDone = (goal: GoalDTO | null | undefined) => !!goal && goalPhase(goal, UNKNOWN).phase === "done";

/* The supervisor's live activity. A finished goal wins; a paused process cannot still be doing its last stage. */
function sessionStatusWord(session: SessionDTO, goal: GoalDTO | null | undefined, supervisor?: AgentDTO | null, alive?: boolean) {
  if (session.status === "resuming") return "Resuming";
  if (goalDone(goal)) return "Done";
  if (session.status === "failed") return "Failed";
  // Paused as the session bar reads it: a root whose pane is gone (alive false) is still paused.
  if (pausedNow(session, supervisor)) return "Paused";
  // The supervisor's own agent is the live feed (the snapshot); the session row only changes on the slower sessions feed.
  const live = supervisor && alive !== false ? supervisor.status : null;
  if (live === "waiting") return "Waiting";
  if ((live ?? session.status) === "pending") return "Pending";
  switch (goal?.stage) {
    case "working": return "Working";
    case "checks": return "Checking";
    case "review": return "Reviewing";
    case "merging": return "Merging";
  }
  const busy = (s: string | null) => s === "processing" || s === "starting";
  // A live status is authoritative over the session feed's, which may be stale.
  return busy(live ?? session.status) ? "Working" : "Idle";
}

/* The word beside a session's title; at rest there is none, and the title has the room. */
function SessionStatus({ word }: { word: string }) {
  if (word === "Idle") return null;
  return (
    <span className={`whole-words max-w-[50%] shrink text-[11px] ${stateAppearance(word.toLowerCase()).wordClass}`} data-testid="session-status" data-state={word.toLowerCase()}>
      {word}
    </span>
  );
}

const PR_LINE: Record<string, { word: string; tone: string }> = {
  ci: { word: "In CI", tone: "text-work" },
  ready: { word: "Ready to merge", tone: "text-pass" },
  failed: { word: "CI failed", tone: "text-ink" },
  fixing: { word: "Fixing CI", tone: "text-work" },
  pushing: { word: "Fix ready, pushing", tone: "text-work" },
};

/* A session with an open PR: a small line under its goal, "PR #391 · In CI, 14 of 18". Unknown
   (or unread) state is just "PR #391", never a guess. Only the PR's number opens the PR: the line spans the
   supervisor's row, so a click anywhere else on it opens the session, as the row above does. */
function PrLine({ goal, working = false, openUrl, onOpen }: { goal: GoalDTO | null | undefined; working?: boolean; openUrl: OpenUrl; onOpen(): void }) {
  const pr = goal?.pr_state;
  if (!pr || !goal?.pr_url) return null;
  const url = goal.pr_url;
  const state = pr.state === "failed" ? ((pr.unpushed ?? 0) > 0 ? "pushing" : working ? "fixing" : "failed") : pr.state;
  const known = PR_LINE[state];
  const status = known ? ` · ${known.word}${pr.state === "ci" && pr.total ? `, ${pr.done} of ${pr.total}` : ""}` : "";
  return (
    <div
      className="max-w-full cursor-pointer truncate py-px pb-[5px] pl-[28px] pr-s1 text-left text-[11.5px] text-ink-3"
      data-testid="session-pr"
      data-state={state}
      title={pr.state === "failed" && pr.failed_checks?.length ? `Failed: ${pr.failed_checks.join(", ")}` : undefined}
      onClick={onOpen}
    >
      <button
        type="button"
        className="hover:underline focus-visible:-outline-offset-2"
        title={`Open ${url}`}
        onClick={(e) => {
          e.stopPropagation();
          void openUrl(url).catch(() => undefined);
        }}
      >
        PR #{pr.number}
      </button>
      <span className={known?.tone}>{status}</span>
    </div>
  );
}

/* The lock after the title of a session kept private from the team. */
function PrivateLock({ root }: { root: string }) {
  const privacy = useSessionPrivacy(useContext(DaemonContext), root);
  if (!privacy?.private) return null;
  return <span className="flex shrink-0 text-ink-3" title="Private: teammates can't see this session's status or log" data-testid="session-lock"><PrivateLockIcon label="Private" /></span>;
}

/* The session row is its supervisor; workers branch directly from it. */
function SessionRows({ session, repo, index, route, navigate, cursor, setCursor, onClose, list, openUrl }: { session: SessionDTO; repo: string; index: number; cursor: string | null; setCursor(key: string): void; onClose: CloseRow; list: RefObject<HTMLElement | null>; openUrl: OpenUrl } & Pick<SidebarProps, "route" | "navigate">) {
  const root = session.id;
  const workspaces = useAppState((s) => s.workspaces);
  const alive = useAppState((s) => s.alive);
  const { hidden } = useSessions();
  const goal = useRowGoal(repo, root);
  const resuming = session.status === "resuming";
  const tree = useMemo(() => sessionTree(workspaces, root, hidden), [workspaces, root, hidden]);
  const word = sessionStatusWord(session, goal, tree?.agent, alive[root]);
  const { appearance, says } = sessionLook(word, tree, alive);
  const members = useMemo(() => agentIds(tree), [tree]);
  const open = route.screen === "session" && route.root === root;
  const key = `session:${root}`;
  const openSession = () => {
    setCursor(key);
    navigate({ screen: "session", root, repo, agent: root });
  };
  // Through: its goal Done, or no goal and every agent in it at rest (the supervisor among them).
  const mine = workspaces.flatMap((ws) => ws.agents ?? []).filter((a) => members.has(a.id));
  const idle = mine.some((a) => a.id === root) && mine.every((a) => AT_REST.has(a.status) || alive[a.id] === false);
  const working = sessionWorking(session, mine, alive);
  const done = goalDone(goal) || (goal === null && idle);
  const model = tree ? modelOf(tree.agent) : "";
  const name = session.name || goal?.goal || session.goal;
  return (
    <li className="flex flex-col gap-px" data-testid={`tree-session-${root}`} data-session={root}>
      <div className={`session-root-row group flex items-center rounded-md ${open || cursor === key ? "bg-here" : "hover:bg-surface/60"}`} data-connected={!!tree?.children.length}>
        <SessionGoal
          text={goal?.goal || session.goal}
          enterCopies={false}
          treeSession={root}
          row={key}
          current={open && (route.agent ?? root) === root ? "page" : undefined}
          className={`flex w-full min-w-0 items-center gap-2 rounded-md py-[5px] pl-2 pr-s1 text-left ${cursor === key ? CURSOR : ""}`}
          title={`${root}${model ? ` · ${model}` : ""} · ${session.status}${index < 9 ? ` · ⌘${index + 1}` : ""}`}
          onOpen={openSession}
        >
          {/* The mark in words is its tooltip, and part of the row's name. */}
          <span className="grid w-3 shrink-0 place-items-center" title={says} data-testid="session-mark" data-state={word.toLowerCase()}>
            <StateMark {...appearance} label={says} />
          </span>
          {/* Short of room, the title keeps 80px and the state's word gives way. The name's tooltip carries the
              model too: the name can fill the row. */}
          <span className="flex min-w-0 flex-1 items-center gap-s1">
            <span className="flex min-w-20 flex-1 items-center gap-1">
              <span data-testid="session-title" title={[name, model].filter(Boolean).join(" · ") || undefined} className="min-w-0 truncate text-[13px] font-medium leading-[1.35] text-ink">{session.name || goal?.summary || session.goal || goal?.goal || <span className="italic text-ink-2">No goal set</span>}</span>
              <PrivateLock root={root} />
            </span>
            <SessionStatus word={done && word === "Idle" ? "Done" : word} />
          </span>
        </SessionGoal>
        {!resuming && <RowClose root={root} onClose={onClose} list={list} />}
      </div>
      <OutsideRow root={root} />
      <PrLine goal={goal} working={working} openUrl={openUrl} onOpen={openSession} />
      {tree ? (
        <ul className="session-tree mb-1">
          {tree.children.map((child) => <AgentRow key={child.agent.id} node={child} route={route} navigate={navigate} repo={repo} root={root} cursor={cursor} setCursor={setCursor} />)}
        </ul>
      ) : (
        <p className="pl-s3 text-xs text-ink-3">no agents yet</p>
      )}
    </li>
  );
}

/* A paused session's Resume (POST /sessions/{root}/continue), which opens
   the session once its chat is back; the engine's refusal, or the
   provider's setup items (Preflight), show under the row. */
function useResume(client: DaemonClient, root: string, repo: string, navigate: SidebarProps["navigate"], refresh: () => Promise<void>) {
  const feed = useSessions();
  const reload = useCallback(async () => {
    await Promise.all([feed.reload(), refresh()]).catch(() => undefined);
  }, [feed, refresh]);
  const opened = useCallback(() => navigate({ screen: "session", root, repo, agent: root }), [navigate, root, repo]);
  return useContinue(client, root, reload, opened);
}

function ResumeButton({ client, root, repo, navigate, refresh }: { client: DaemonClient; root: string; repo: string; refresh: () => Promise<void> } & Pick<SidebarProps, "navigate">) {
  const recovery = useResume(client, root, repo, navigate, refresh);
  return (
    <>
      <button
        type="button"
        className="mt-[4px] shrink-0 whitespace-nowrap rounded-sm border border-line-strong px-1.5 py-px text-[10.5px] font-medium text-ink-2 hover:text-ink disabled:opacity-50"
        title="Continue the session and open its chat"
        data-testid={`session-resume-${root}`}
        data-session-start={root}
        disabled={recovery.busy}
        onClick={() => void recovery.resume()}
      >
        Resume
      </button>
      {(recovery.notice?.failed || recovery.preflight) && (
        <div className="order-last basis-full pl-s3">
          {recovery.notice?.failed && (
            <p role="alert" className="text-xs text-fail">
              {recovery.notice.text}
            </p>
          )}
          {recovery.preflight && <Preflight preflight={recovery.preflight} onRefresh={recovery.setPreflight} onLaunch={() => void recovery.resume()} launchLabel="Resume" repo={repo} />}
        </div>
      )}
    </>
  );
}

/* A paused or failed session, dimmed at the foot of its repo's group: its goal, and how long ago it stopped; Resume; a close on hover or focus. Its group and its second line say it is paused, so beside its name only "Done" or "Failed" is said. */
function PausedRow({ session, repo, route, navigate, refresh, cursor, setCursor, onClose, list, openUrl }: { session: SessionDTO; repo: string; refresh: () => Promise<void>; cursor: string | null; setCursor(key: string): void; onClose: CloseRow; list: RefObject<HTMLElement | null>; openUrl: OpenUrl } & Pick<SidebarProps, "route" | "navigate">) {
  const root = session.id;
  const workspaces = useAppState((s) => s.workspaces);
  const alive = useAppState((s) => s.alive);
  const { hidden } = useSessions();
  const tree = sessionTree(workspaces, root, hidden);
  const members = agentIds(tree);
  const mine = workspaces.flatMap((ws) => ws.agents ?? []).filter((a) => members.has(a.id));
  const client = useContext(DaemonContext);
  const open = route.screen === "session" && route.root === root;
  const key = `session:${root}`;
  const openSession = () => {
    setCursor(key);
    navigate({ screen: "session", root, repo, agent: root });
  };
  const age = formatAge(Date.now() / 1000 - (session.status_since ?? session.created_at));
  const goal = useRowGoal(repo, root);
  const word = sessionStatusWord(session, goal);
  // A failed one may be the person's to fix (its sign-in lapsed), and its workers may run on.
  const { appearance, says } = sessionLook(word, word === "Failed" ? tree : null, alive);
  return (
    <li className="group relative flex flex-wrap items-start gap-0.5 pr-s1">
      <button
        type="button"
        className={`flex min-w-0 flex-1 items-start gap-s1 rounded-md px-2 py-[5px] text-left hover:opacity-100 ${open || cursor === key ? "bg-here" : ""} ${cursor === key ? CURSOR : ""}`}
        aria-current={open ? "page" : undefined}
        data-tree-session={root}
        data-row={key}
        title={`${root} · ${session.status}`}
        onClick={openSession}
      >
        <span className="mt-[3px] grid w-3 shrink-0 place-items-center">
          <StateMark {...appearance} label={says} />
        </span>
        <span className="min-w-0 flex-1">
          <span className="flex items-center gap-1">
            <span title={session.name || session.goal || undefined} className="min-w-0 truncate text-[13px] leading-[1.35] text-ink-2">{session.name || session.goal || <span className="italic">No goal set</span>}</span>
            <PrivateLock root={root} />
          </span>
          <span className="block truncate text-[11.5px] text-ink-2">
            <span className="font-mono text-[11px]">{root}</span> · {session.status}
            {age !== "just now" && ` ${age}`}
          </span>
        </span>
        {word !== "Paused" && <SessionStatus word={word} />}
      </button>
      {client && <ResumeButton client={client} root={root} repo={repo} navigate={navigate} refresh={refresh} />}
      <RowClose root={root} onClose={onClose} list={list} />
      <OutsideRow root={root} />
      <div className="basis-full"><PrLine goal={goal} working={sessionWorking(session, mine, alive)} openUrl={openUrl} onOpen={openSession} /></div>
    </li>
  );
}

/* The Inbox's place and its count (design/options-v3/C2b-inbox-only): the
   one entry about what needs a person, everything else about attention
   being the Inbox page's. The app's own update item counts too
   (store/appUpdates.ts). */
function InboxPlace({ route, on, onOpen }: Pick<SidebarProps, "route"> & { on: boolean; onOpen(): void }) {
  const total = useInboxAttention(sidebarWaitingCount);
  // A count that rose since last drawn: the pill glows once (a new key restarts the animation).
  // The sidebar is always there: an item that leaves the inbox while the page is closed is new when it returns.
  const inbox = useAppState((s) => s.inbox);
  const synced = useAppState((s) => s.synced);
  useEffect(() => {
    if (!synced) return;
    pruneShown(inbox.map(seenKey));
    pruneAside(inbox.map(seenKey));
  }, [inbox, synced]);
  const last = useRef(total);
  const [pulse, setPulse] = useState(0);
  useEffect(() => {
    if (total > last.current) setPulse((p) => p + 1);
    last.current = total;
  }, [total]);
  return (
    <PlaceButton place="inbox" label="Inbox" icon={<InboxPlaceIcon />} on={on} unread={total > 0} says={total > 0 ? needYou(total) : undefined}
      aria-current={route.screen === "inbox" ? "page" : undefined} data-testid="inbox-link" data-walkthrough="inbox" onClick={onOpen}
      mark={total > 0 && (
        <span key={pulse} className="place-nb" data-inbox data-wide={total > 9 || undefined} data-pulse={pulse > 0 || undefined} data-testid="inbox-badge" aria-hidden>
          {capped(total)}
        </span>
      )} />
  );
}

/* Team chat's groups (card c1; spec.md UC-10, UC-11, UC-35): Channels and Direct messages, each opening
   its conversation, with a create control. Nothing shows while chat is off. Each row carries its unread
   mark (c2, store/chat.ts convMark). */
function ChatGroups({ route, navigate }: Pick<SidebarProps, "route" | "navigate">) {
  const peopleFor = useDirectPeople();
  const client = useContext(DaemonContext);
  const store = useStore();
  const on = useAppState((s) => s.chat.on);
  const unavailable = useAppState((s) => s.chat.link === "unavailable");
  const offForOrg = useAppState((s) => !s.chat.on && s.chat.whyOff === "chat_off" && !!s.chat.wasOn);
  const gen = useAppState((s) => s.chat.gen);
  const org = useAppState((s) => s.chat.org);
  const sub = useAppState((s) => s.chat.me?.sub);
  const currentAccount = useCallback(() => {
    const chat = store.getState().chat;
    return chat.on && chat.gen === gen && chat.org === org && chat.me?.sub === sub;
  }, [store, gen, org, sub]);
  const order = useAppState((s) => s.chat.order);
  const convs = useAppState((s) => s.chat.convs);
  // The open New message sheet: an object of its own each time, so one dismissed knows another by it.
  const [creating, setCreating] = useState<object | null>(null);
  const activeSheet = useRef(creating);
  useLayoutEffect(() => {
    activeSheet.current = creating;
    return () => { activeSheet.current = null; };
  }, [creating]);
  const rows = order.map((c) => convs[c]).filter((r) => r !== undefined);
  // Turned off for the organization: said where the channels would be.
  if (offForOrg) return (
    <div className="shrink-0" data-testid="chat-off">
      <p className="px-2 pb-2.5 text-xs text-ink-3">Team chat is off. Channels and direct messages are hidden for everyone.{" "}
        <button type="button" className="text-ink underline underline-offset-2" onClick={() => navigate({ screen: "settings", tab: "organization" })}>Settings</button></p>
    </div>
  );
  // A server with no Team chat: only what this machine already holds is listed, and nothing can be made.
  if (!on || (unavailable && rows.length === 0)) return null;
  const channels = rows.filter((r) => r.type === "channel");
  const direct = rows.filter((r) => r.type !== "channel" && r.type !== "session");
  const open = (conv: string) => navigate({ screen: "chat", conv });
  const row = (r: (typeof rows)[number]) => {
    const current = route.screen === "chat" && route.conv === r.conv;
    // c2's marks (UC-60, UC-61): a bold name for unread messages, direct ones included, and a number only
    // for mentions; a muted conversation shows only a mention. The button's name says the same.
    const mark = convMark(r);
    const people = r.type === "dm" ? peopleFor(r) : undefined;
    const label = convTitle(r, people);
    const says = [label, mark.count > 0 ? `${mark.count} ${mark.count === 1 ? "mention" : "mentions"}` : mark.state === "unread" && "unread", r.muted && "muted"].filter(Boolean).join(", ");
    return (
      <li key={r.conv}>
        <button type="button" aria-label={says} data-conv={r.conv} data-mark={mark.state} data-muted={r.muted || undefined} aria-current={current ? "page" : undefined} onClick={() => open(r.conv)}
          title={r.muted ? "Muted" : mark.state !== "none" ? "Unread messages" : undefined}
          className={`flex min-h-[30px] w-full items-center gap-2 rounded-[var(--r)] px-2 py-1 text-left text-sm leading-[22px] ${current ? "bg-here text-ink" : "text-ink-2 hover:bg-surface-2 hover:text-ink"}`}>
          {r.type === "channel" ? <span className="w-3 shrink-0 text-center font-mono text-ink-3" aria-hidden="true">#</span> : people?.length ? (
            <span className="flex shrink-0 gap-0.5">
              {people.slice(0, 2).map((p) => <PersonAvatar key={p.sub} name={p.name || p.handle || ""} sub={p.sub ?? undefined} quiet size="sm" />)}
            </span>
          ) : <span className="size-5 shrink-0 rounded-full border border-line bg-surface-2" aria-hidden="true" />}
          <span className={`min-w-0 flex-1 truncate ${mark.state !== "none" ? "font-semibold" : ""} ${r.muted ? "text-ink-3" : mark.state !== "none" ? "text-ink" : ""}`}>{label}</span>
          {mark.count > 0 && <span className="min-w-[18px] shrink-0 rounded-full bg-surface-2 px-[5px] text-center font-mono text-[11px] font-semibold leading-[18px] text-ink" data-testid="conv-count">{mark.count}</span>}
          {r.muted && <span aria-hidden="true" className="flex shrink-0 text-ink-3"><BellOffIcon size={12} /></span>}
        </button>
      </li>
    );
  };
  const heading = (label: string, add: string, onAdd: () => void, current = false) => (
    <div className="flex min-h-7 shrink-0 items-center pl-2 text-[11px] font-semibold uppercase tracking-[0.08em] text-ink-3">
      {label}
      {client && org && sub && !unavailable && <button type="button" className={`ml-auto inline-flex size-7 items-center justify-center rounded-sm text-base font-normal hover:bg-surface-2 hover:text-ink ${current ? "bg-[var(--here,var(--surface-2))] text-ink" : "text-ink-3"}`} aria-label={add} title={add} aria-current={current ? "page" : undefined} onClick={onAdd}>+</button>}
    </div>
  );
  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-y-auto" data-testid="chat-groups">
      {(!unavailable || channels.length > 0) && <>
        {heading("Channels", "Find or create a channel", () => { setCreating(null); navigate({ screen: "channels" }); }, route.screen === "channels")}
        <ul aria-label="Channels" className="flex flex-col">{channels.map(row)}</ul>
      </>}
      {(!unavailable || direct.length > 0) && <>
        {channels.length > 0 && <div className="h-4 shrink-0" aria-hidden="true" />}
        {heading("Direct messages", "New message", () => setCreating({}))}
        <ul aria-label="Direct messages" className="flex flex-col pb-1">{direct.map(row)}</ul>
      </>}
      {creating && client && org && sub && (
        <NewMessage client={client} account={{ org, sub }} currentAccount={currentAccount}
          onClose={() => setCreating(null)}
          onCreated={(conv) => {
            // Starting a DM can return an existing pair whose unread state has since changed.
            const row = { ...conv, ...store.getState().chat.convs[conv.conv] };
            store.dispatch({ type: "chat_conv", conv: conv.conv, row });
            // A dismissed sheet still created the conversation, but no longer owns navigation.
            if (activeSheet.current !== creating || !currentAccount()) return;
            setCreating(null);
            open(conv.conv);
          }} />
      )}
    </div>
  );
}

/* The handle between the context and the tree: drags with the mouse, and
   moves with ↑ ↓ for the keyboard. */
function Handle({ height, onChange }: { height: number; onChange(next: number): void }) {
  const [dragging, setDragging] = useState(false);
  const start = useRef<{ y: number; h: number; split: number } | null>(null);
  const bar = useRef<HTMLDivElement>(null);
  // Where the context ends now, short of the split while it has less to show. The handle moves from there:
  // up it takes hold at once, and down it never lowers the split.
  const drawn = () => Math.min(height, bar.current?.previousElementSibling?.getBoundingClientRect().height || height);
  const moved = (from: number, by: number, was: number) => clampSplit(by < 0 ? from + by : Math.max(was, from + by));
  const down = (e: ReactMouseEvent) => {
    start.current = { y: e.clientY, h: drawn(), split: height };
    setDragging(true);
    e.preventDefault();
  };
  useEffect(() => {
    if (!dragging) return;
    const move = (e: MouseEvent) => {
      if (start.current) onChange(moved(start.current.h, e.clientY - start.current.y, start.current.split));
    };
    const up = () => {
      start.current = null;
      setDragging(false);
    };
    window.addEventListener("mousemove", move);
    window.addEventListener("mouseup", up);
    return () => {
      window.removeEventListener("mousemove", move);
      window.removeEventListener("mouseup", up);
    };
  }, [dragging, onChange]);
  const keys = (e: KeyboardEvent) => {
    if (e.key === "ArrowUp") onChange(moved(drawn(), -24, height));
    else if (e.key === "ArrowDown") onChange(moved(drawn(), 24, height));
    else return;
    e.preventDefault();
  };
  return (
    <div
      ref={bar}
      role="separator"
      aria-orientation="horizontal"
      aria-label="Resize the session's context"
      aria-valuenow={Math.round(height)}
      aria-valuemin={SPLIT_MIN}
      tabIndex={0}
      className="side-handle relative flex h-3.5 shrink-0 items-center justify-center outline-none before:absolute before:inset-x-2 before:top-1/2 before:h-px before:bg-line"
      data-testid="split-handle"
      data-dragging={dragging}
      onMouseDown={down}
      onKeyDown={keys}
    >
      <i className="relative z-10" />
    </div>
  );
}

/* Two session routes that differ only in the sheet over the chat: the same session, repo and
   selected agent (none selected is the root, as the session screen reads it), another sheet. */
const sheetOnly = (a: Extract<Route, { screen: "session" }>, b: Extract<Route, { screen: "session" }>) =>
  a.root === b.root && a.repo === b.repo && (a.agent ?? a.root) === (b.agent ?? b.root) && JSON.stringify(a.sheet ?? null) !== JSON.stringify(b.sheet ?? null);

/* Something opened or closed over the page already there (a sheet over a session, a thread beside a
   conversation), which moves neither the panel nor the folds. */
const samePage = (a: Route, b: Route) =>
  (a.screen === "session" && b.screen === "session" && sheetOnly(a, b))
  || (a.screen === "chat" && b.screen === "chat" && a.conv === b.conv && (a.thread !== b.thread || a.at !== b.at));

/* No project at all yet, on New session: the first run's slim rail stands in for the sidebar (and the page
   beside it is no card). Someone with a Chat place (`chat`, chatListed) keeps the sidebar: their channels are in it. */
export const firstRunRail = (repos: readonly unknown[] | null, route: Route, chat: boolean) => repos !== null && repos.length === 0 && route.screen === "new" && !chat;

export function Sidebar({ route, navigate, refresh, openUrl, onBackFromSettings, onToggleLibrary, libraryCounts }: SidebarProps) {
  const tab = settingsTab(route);
  const chat = useAppState((s) => chatServed(s.chat));
  // Drops an open New message on an account change.
  const chatAccount = useAppState((s) => `${s.chat.gen}:${chatDraftKey(s.chat, "")}`);
  const railOpen = inProfileRail(route);
  const libraryOpen = inLibrary(route);
  const media = useMediaEnabled();
  const back = useCallback(() => (onBackFromSettings ? onBackFromSettings() : navigate({ screen: "new" })), [onBackFromSettings, navigate]);
  const toggleLibrary = useCallback(() => {
    if (onToggleLibrary) onToggleLibrary();
    else if (libraryOpen) back();
    else navigate({ screen: "knowledge" });
  }, [onToggleLibrary, libraryOpen, back, navigate]);
  // The Library's folders (see useLibraryFolders); a daemon that can't say shows none.
  const folderClient = useContext(DaemonContext);
  const { folders, create: createFolder, move: moveDoc } = useLibraryFolders(folderClient, libraryOpen);
  // Designs waiting on the person: the plans in the Inbox.
  const plansWaiting = useAppState((s) => s.inbox.filter((item) => item.kind === "plan").length);
  // The designs, with what each one's detail says: the stage counts (with what the Inbox says waits on
  // the person) and the folders' counts. A move reads them again, the design's folder having changed.
  const libraryDocs = useLibraryDocs(folderClient, libraryOpen, useLibraryChanges());
  const inbox = useAppState((s) => s.inbox);
  const docStageCounts = useMemo(() => stageCounts(libraryDocs.docs, docQueue(inbox), libraryDocs.records), [inbox, libraryDocs]);
  const { repos, sessions, error: feedError, closeError, close, after, hidden } = useSessions();
  const [cursor, setCursor] = useState<string | null>(null);
  const [split, setSplit] = useState(readSplit);
  const [pausedOpen, setPausedOpen] = useState(readPausedOpen);
  const list = useRef<HTMLElement>(null);
  // The place that is on in the rail, and the list in the panel (the last of Chat and Sessions: the Inbox
  // keeps it beside its page). Both follow the page until the person picks another.
  const [picked, setPlace] = useState<Place | null>(() => placeOf(route) ?? null);
  const [lastPanel, setPanel] = useState<List>(() => (placeOf(route) === "chat" ? "chat" : "sessions"));
  // The pages last open in Chat and in Sessions, without what was open over them.
  const lastPages = useRef<Partial<Record<List, Route>>>({});
  // The place just picked in the rail: a narrow window opens its list over its page once that is there.
  const asked = useRef<List | null>(null);
  // A narrow window has no room for the lists beside the page: a place opens its own over it (`peek`, never
  // set while there is room, or Escape would close nothing instead of what is open on the page).
  const { folded: narrow } = useRailWidth(LISTS_FOLD, "window");
  const [peek, setPeek] = useState(false);
  useLayoutEffect(() => setPeek(false), [narrow]);
  const frame = useRef<HTMLElement>(null);
  // What opened the list, which gets the focus back.
  const opener = useRef<HTMLButtonElement>(null);
  useDismiss(peek, () => setPeek(false), opener, frame);
  const chatPlace = useChatPlace();
  const chatOn = useAppState((s) => s.chat.on);
  const panel: List = chatPlace.shown ? lastPanel : "sessions";
  const place = picked === "chat" ? panel : picked;
  const swapped = railOpen || libraryOpen;
  const showPanel = (next: List) => (e: ReactMouseEvent<HTMLButtonElement>) => {
    opener.current = e.currentTarget;
    setPlace(next);
    setPanel(next);
    // With Team chat off its list only says so: there is no page to open.
    if (placeOf(route) === next || (next === "chat" && !chatOn)) {
      if (swapped) {
        asked.current = next;
        back();
      } else setPeek(narrow && !(peek && place === next));
      return;
    }
    asked.current = next;
    navigate(pageOf(next));
  };
  const orgName = useAppState((s) => s.account?.orgs?.find((o) => o.id === s.chat.org)?.name);
  const noRefresh = useCallback(() => Promise.resolve(), []);
  const { usage, saved, checking, error: usageError } = useUsage();
  const { rows: providerRows } = useProviders();

  // The live sessions in reading order (⌘1-9), and the paused ones after them.
  // The practice repos last, each grouped as "Practice run" rather than by their folder's name.
  const ordered = useMemo(() => (repos ? [...repos.filter((r) => !r.demo), ...repos.filter((r) => r.demo)] : null), [repos]);
  const live = useMemo(() => (ordered ?? []).flatMap((repo) => (sessions[repo.repo_root] ?? []).filter((s) => !isPaused(s)).map((session) => ({ session, repo: repo.repo_root }))), [ordered, sessions]);
  const paused = useMemo(() => (ordered ?? []).flatMap((repo) => (sessions[repo.repo_root] ?? []).filter(isPaused).map((session) => ({ session, repo: repo.repo_root }))), [ordered, sessions]);
  const all = useMemo(() => [...live, ...paused], [live, paused]);
  const { forecasts, saving } = useForecasts(ordered?.[0]?.repo_root, usage);

  // The context pane's session: the one on screen, else the one kept from last time, while it is listed.
  const selected = useMemo<SessionRef | null>(() => {
    const here = routeSession(route);
    const listed = (ref: SessionRef | null) => (ref && all.some((r) => r.session.id === ref.root && r.repo === ref.repo) ? ref : null);
    // A session route must never show another session's goal or actions when its row leaves the feed.
    if (here) return listed(here);
    return listed(readLastSession()) ?? (all[0] ? { root: all[0].session.id, repo: all[0].repo } : null);
  }, [route, all]);

  // Where a place in the rail goes: its last page while that is still there, else its first one.
  const convs = useAppState((s) => s.chat.convs);
  const pageOf = (next: List): Route => {
    const last = lastPages.current[next];
    if (next === "chat") return last && (last.screen !== "chat" || convs[last.conv]) ? last : { screen: "channels" };
    if (last && (last.screen !== "session" || all.some((r) => r.session.id === last.root && r.repo === last.repo))) return last;
    return selected ? { screen: "session", ...selected, agent: selected.root } : { screen: "new" };
  };

  // The model the selected session's own agent last ran on, from the agents the snapshot already lists.
  const workspaces = useAppState((s) => s.workspaces);
  const alive = useAppState((s) => s.alive);
  // Only what a row below shows at work: not one at rest, nor one of no session (a command-line review, a question's reader).
  const runningAgents = useMemo(() => {
    const members = new Set(all.flatMap(({ session }) => [...agentIds(sessionTree(workspaces, session.id, hidden))]));
    return workspaces.flatMap((ws) => ws.agents ?? []).filter((a) => members.has(a.id) && busy(a.status) && alive[a.id] !== false).length;
  }, [workspaces, alive, all, hidden]);
  const agent = useMemo(() => workspaces.flatMap((ws) => ws.agents ?? []).find((a) => a.id === selected?.root), [workspaces, selected]);
  // The footer's providers, two at most: an open session's supervisor first, then the fullest plan reading.
  // A session follows its own provider only, so without its reading the footer shows none. Live readings win over saved ones.
  const readings = new Map<string, WeeklyReading>();
  for (const reading of [...(usage?.providers.flatMap((provider) => weeklyReading(provider) ?? groupedWeekly(provider) ?? []) ?? []), ...saved]) {
    if (!readings.has(reading.provider)) readings.set(reading.provider, reading);
  }
  // Every connected provider gets an entry: one with no reading yet (or a limit) shows neutral (or red) rather than none.
  const withReading = [...readings.values()].map((r) => ({ ...r, limited: usage?.providers.find((p) => p.provider === r.provider)?.limited ?? false }));
  // Connected: the provider's row in the providers feed when it has one (not signed out), else usage knows it.
  const rowOf = (name: string) => providerRows?.find((r) => r.provider === name);
  const withoutReading = (usage?.providers ?? [])
    .filter((p) => {
      const row = rowOf(p.provider);
      return (row ? connected(row) && row.signed_in !== false : p.known) && !readings.has(p.provider);
    })
    .map((p) => ({ provider: p.provider, used: null, resetsAt: p.limited ? p.limited_until : null, limited: p.limited }));
  // A limit comes first (it is what the user must see), then the fullest reading, then a provider with none.
  const ranked = [...withReading, ...withoutReading].sort((a, b) => Number(b.limited) - Number(a.limited) || (b.used ?? -1) - (a.used ?? -1));
  const sessionProvider = route.screen === "session" ? agent?.provider : undefined;
  const supervisor = ranked.find((entry) => entry.provider === sessionProvider);
  const footed = route.screen === "session"
    ? (supervisor ? [supervisor, ...ranked.filter((entry) => entry !== supervisor)] : [])
    : ranked;
  const shown: ShownProvider[] = footed.slice(0, 2).map((entry) => {
    const warned = saving.includes(entry.provider);
    // Saving may be for one model's cap, whose own forecast is the one running short.
    const forecast = forecasts.find((f) => f.provider === entry.provider && (!warned || f.state === "shortfall"));
    // A confirmed limit wins over the forecast, which may be stale or from another repo.
    const status: UsageStatus = entry.limited ? "limit" : !forecast ? "unknown" : warned ? "warn" : FORECAST_STATUS[forecast.state];
    return { ...entry, exhaustsAt: exhaustionOf(forecast), status };
  });
  const liveWarning = usage?.providers.find((p) => p.provider === (sessionProvider ?? shown[0]?.provider));
  const warning = !!liveWarning && (liveWarning.limited || planWindows(liveWarning).some((window) => window.used >= WARN));
  const checkingUsage = checking && (route.screen !== "session" || agent?.provider === "claude" || agent?.provider === "codex");

  // The panel follows the page on each navigation; a sheet opening or closing over the session
  // (a visual, Review changes) isn't one, so Back finds the panel as it was left.
  const lastRoute = useRef(route);
  useLayoutEffect(() => {
    const was = lastRoute.current;
    lastRoute.current = route;
    // A list opened over the page goes with any move, a sheet's too; one just asked for opens over its page.
    const next = asked.current ?? placeOf(route);
    setPeek(narrow && asked.current !== null);
    asked.current = null;
    if (route.screen === "chat") lastPages.current.chat = { screen: "chat", conv: route.conv, thread: route.thread };
    else if (route.screen === "channels") lastPages.current.chat = route;
    else if (route.screen === "session") lastPages.current.sessions = { screen: "session", root: route.root, repo: route.repo, agent: route.agent };
    else if (route.screen === "new") lastPages.current.sessions = { screen: "new" };
    if (samePage(was, route)) return;
    if (next !== undefined) setPlace(next);
    if (next === "chat" || next === "sessions") setPanel(next);
  }, [route]);

  const resize = useCallback((next: number) => {
    setSplit(next);
    writeSplit(next);
  }, []);

  // A row's close: the row goes at once; the view moves on only when that session was on screen.
  const closeRow = useCallback(
    (root: string) => {
      if (route.screen === "session" && route.root === root) navigate(after(root));
      void close(root);
    },
    [route, navigate, after, close],
  );

  const togglePaused = useCallback((repo: string) => {
    setPausedOpen((open) => {
      const next = new Set(open);
      if (next.has(repo)) next.delete(repo);
      else next.add(repo);
      writePausedOpen(next);
      return next;
    });
  }, []);

  /* The rows as drawn, in order: what ↑ ↓ move through. */
  const rows = useCallback((): RowRef[] => {
    const out: RowRef[] = [];
    for (const el of list.current?.querySelectorAll<HTMLButtonElement>("button[data-row]") ?? []) {
      const key = el.dataset.row!;
      const root = el.dataset.treeSession ?? el.closest<HTMLElement>("[data-session]")?.dataset.session ?? "";
      const repo = all.find((r) => r.session.id === root)?.repo ?? "";
      out.push({ key, route: { screen: "session", root, repo, agent: el.dataset.treeAgent ?? root } });
    }
    return out;
  }, [all]);

  // The keyboard's row follows the route: the row on screen is where keys start.
  useEffect(() => {
    if (route.screen === "session") setCursor(route.agent && route.agent !== route.root ? `agent:${route.agent}` : `session:${route.root}`);
  }, [route]);

  const keys = (e: KeyboardEvent<HTMLElement>) => {
    const target = e.target as HTMLElement;
    if (target !== e.currentTarget && target.closest("button, a, input, textarea, select")) return;
    const rowsNow = rows();
    if (rowsNow.length === 0) return;
    const at = rowsNow.findIndex((r) => r.key === cursor);
    const move = (row: RowRef) => {
      setCursor(row.key);
      // The cursor is kept on the list rather than focusing each button: bring its row into view explicitly.
      const button = [...(list.current?.querySelectorAll<HTMLButtonElement>("button[data-row]") ?? [])].find((el) => el.dataset.row === row.key);
      button?.scrollIntoView?.({ block: "nearest", inline: "nearest" });
    };
    switch (e.key) {
      case "ArrowDown":
      case "j":
        move(rowsNow[Math.min(at + 1, rowsNow.length - 1)]);
        break;
      case "ArrowUp":
      case "k":
        move(rowsNow[Math.max(at - 1, 0)]);
        break;
      case "Enter": {
        const row = rowsNow[at] ?? rowsNow[0];
        if (row) navigate(row.route);
        break;
      }
      default:
        return;
    }
    e.preventDefault();
  };

  // ⌘1-9 (Ctrl on Linux and Windows) jump to a live session; ⌘N starts one; ⌘L opens the Library and,
  // from it, goes back (Ctrl+L off a Mac, but never from a terminal, where it clears the screen).
  useEffect(() => {
    const jump = (e: globalThis.KeyboardEvent) => {
      if (!(e.metaKey || e.ctrlKey) || e.altKey || e.shiftKey) return;
      if (e.key.toLowerCase() === "l") {
        if (e.metaKey ? e.ctrlKey : onMac() || inTerminal(e.target)) return;
        e.preventDefault();
        toggleLibrary();
        return;
      }
      if (e.key === "n") {
        e.preventDefault();
        navigate({ screen: "new" });
        return;
      }
      const n = Number(e.key);
      if (!Number.isInteger(n) || n < 1 || n > 9) return;
      const target = live[n - 1];
      if (!target) return;
      e.preventDefault();
      navigate({ screen: "session", root: target.session.id, repo: target.repo, agent: target.session.id });
    };
    window.addEventListener("keydown", jump);
    return () => window.removeEventListener("keydown", jump);
  }, [live, navigate, toggleLibrary]);

  if (firstRunRail(repos, route, chatPlace.shown)) return <SlimRail route={route} navigate={navigate} />;

  // The list on screen: beside the page, or in a narrow window opened over it.
  const visible = swapped || (narrow && !peek) ? null : panel;
  let index = 0;
  return (
    <aside ref={frame} className="side flex min-h-0 max-w-full shrink-0 flex-col bg-canvas-2 text-[13px] text-ink" aria-label="Sidebar" data-testid="sidebar">
      <div className="flex min-h-0 flex-1">
      <div role="group" aria-label="Places" className="flex w-[52px] shrink-0 flex-col items-center border-r border-line pl-px" data-testid="place-rail">
        <div className="flex h-[60px] shrink-0 items-center pt-2">
          {media ? <ProductSwitch compact current="dev" onSwitch={() => navigate({ screen: "media" })} />
            : <Logo mark className="text-[15px]" onHome={() => navigate({ screen: "new" })} />}
        </div>
        <InboxPlace route={route} on={place === "inbox"} onOpen={() => { setPlace("inbox"); setPeek(false); navigate({ screen: "inbox" }); }} />
        {chatPlace.shown && (
          <PlaceButton place="chat" label="Chat" icon={<ChatPlaceIcon />} on={place === "chat"} unread={chatPlace.unread} aria-expanded={visible === "chat"} onClick={showPanel("chat")}
            says={chatPlace.mentions > 0 ? `${chatPlace.mentions} ${chatPlace.mentions === 1 ? "mention" : "mentions"}` : chatPlace.unread ? "unread" : undefined}
            mark={chatPlace.mentions > 0 ? <span className="place-nb" data-wide={chatPlace.mentions > 9 || undefined} data-testid="chat-badge" aria-hidden>{capped(chatPlace.mentions)}</span>
              : chatPlace.unread && <span className="place-dot bg-ink-3" data-testid="chat-dot" aria-hidden />} />
        )}
        <PlaceButton place="sessions" label="Sessions" icon={<SessionsPlaceIcon />} on={place === "sessions"} aria-expanded={visible === "sessions"} onClick={showPanel("sessions")} />
        <LibraryPlace open={libraryOpen} on={place === "library"} waiting={plansWaiting} onToggle={toggleLibrary} />
      </div>
      <div className={`side-panel flex min-h-0 shrink-0 flex-col gap-[10px] px-2 ${swapped ? "pt-[18px]" : ""}`} data-testid="side-panel" data-panel={swapped ? undefined : panel} data-peek={swapped ? undefined : peek ? "open" : "closed"}>
      {railOpen && <SettingsRail tab={tab} page={railPage(route)} onBack={back} onTab={(tab) => navigate({ screen: "settings", tab, repo: "repo" in route ? route.repo : undefined })} onPage={(page) => navigate({ screen: page })} />}
      {route.screen === "knowledge" && <LibraryRail route={route} counts={{ ...libraryCounts, all: libraryDocs.docs.length, stages: docStageCounts }} folders={folders} docs={libraryDocs.docs} records={libraryDocs.records} repos={repos} onCreateFolder={folderClient ? createFolder : undefined} onMoveDoc={folderClient ? moveDoc : undefined} navigate={navigate} onBack={back} />}
      <div hidden={swapped} className={swapped ? "hidden" : "contents"}>
      <div className="-mb-1.5 flex h-[60px] shrink-0 items-center gap-1.5 pl-2 pt-2">
        <h1 className="min-w-0 truncate text-[20px] font-[650] leading-7 tracking-[-0.02em]">{panel === "chat" ? orgName ?? "Chat" : "Sessions"}</h1>
        {panel === "sessions" && runningAgents > 0 && (
          <span
            className="inline-flex h-[18px] shrink-0 items-center gap-1 rounded-full bg-surface-2 px-1 font-mono text-[11px] font-bold leading-none text-work"
            title={`${runningAgents} agent${runningAgents === 1 ? "" : "s"} running`}
            aria-label={`${runningAgents} agent${runningAgents === 1 ? "" : "s"} running`}
          >
            <StateMark {...stateAppearance("working")} />
            {runningAgents}
          </span>
        )}
        <button
          type="button"
          className={`ml-auto flex h-[30px] shrink-0 items-center gap-1 rounded-md border border-pass/40 pl-1.5 pr-2 text-[13px] font-medium text-pass hover:bg-pass/20 focus-visible:outline-2 focus-visible:outline-ink ${route.screen === "new" ? "bg-pass/20" : "bg-pass/12"}`}
          aria-current={route.screen === "new" ? "page" : undefined}
          title="New session (⌘N)"
          data-walkthrough="new-session"
          onClick={() => navigate({ screen: "new" })}
        >
          <NewSessionIcon />
          New session
        </button>
      </div>
      {/* Both lists stay mounted, so each keeps its folds, its scroll and what it has open. */}
      <div hidden={panel !== "chat"} className={panel === "chat" ? "flex min-h-0 flex-1 flex-col" : "hidden"}>
        {chatPlace.shown && <ChatGroups key={chatAccount} route={route} navigate={navigate} />}
      </div>
      <div hidden={panel !== "sessions"} className={panel === "sessions" ? "contents" : "hidden"}>
      <SessionContext session={selected} route={route} navigate={navigate} refresh={refresh ?? noRefresh} openUrl={openUrl} split={split} />
      <Handle height={split} onChange={resize} />
      <OutsideSessions client={folderClient}>
      <nav ref={list} aria-label="Sessions" className="side-sessions flex min-h-0 flex-1 flex-col gap-4 overflow-auto outline-none focus-visible:ring-1 focus-visible:ring-ink" tabIndex={0} onKeyDown={keys}>
        {/* A close the engine refused: the session is back in its place, and this says why. */}
        {closeError && (
          <p className="px-s1 text-xs text-fail" data-testid="close-error">
            {closeError}
          </p>
        )}
        {repos === null ? (
          <p className={`px-s1 text-xs ${feedError ? "text-fail" : "text-ink-3"}`}>{feedError ? `Couldn't load the sessions: ${feedError}` : "Loading…"}</p>
        ) : repos.length === 0 ? (
          <p className="px-s1 text-xs text-ink-3">No project yet. Open a folder or clone a repository to start.</p>
        ) : (
          (ordered ?? repos).map((repo) => {
            const here = live.filter((r) => r.repo === repo.repo_root);
            const rested = paused.filter((r) => r.repo === repo.repo_root);
            if (here.length === 0 && rested.length === 0) return null;
            return (
              <div key={repo.repo_root} className="flex flex-col" data-testid={`repo-${repo.name}`} data-demo={repo.demo || undefined}>
                {repo.demo ? (
                  <div className={REPO_HEADING} title={repo.repo_root}>
                    Practice run
                  </div>
                ) : (
                  <button
                    type="button"
                    className={`${REPO_HEADING} truncate text-left hover:text-ink`}
                    title={`${repo.repo_root}: project settings`}
                    aria-label={`Project settings for ${repo.name}`}
                    onClick={() => navigate({ screen: "project-settings", repo: repo.repo_root })}
                  >
                    {repo.name}
                  </button>
                )}
                <ul className="flex flex-col gap-px">
                  {here.map(({ session }) => (
                    <SessionRows
                      key={session.id}
                      session={session}
                      repo={repo.repo_root}
                      index={index++}
                      route={route}
                      navigate={navigate}
                      cursor={cursor}
                      setCursor={setCursor}
                      onClose={closeRow}
                      list={list}
                      openUrl={openUrl ?? openExternal}
                    />
                  ))}
                  {rested.length > 0 && (
                    <li>
                      <button
                        type="button"
                        className="flex w-full items-center gap-s1 rounded-md px-s1 py-[5px] text-left text-[11.5px] text-ink-3 hover:bg-surface/60 hover:text-ink"
                        aria-expanded={pausedOpen.has(repo.repo_root)}
                        data-testid={`paused-toggle-${repo.name}`}
                        onClick={() => togglePaused(repo.repo_root)}
                      >
                        <span className="w-3 shrink-0 text-center text-[16px] leading-none" aria-hidden>
                          {pausedOpen.has(repo.repo_root) ? "▾" : "▸"}
                        </span>
                        Paused · {rested.length}
                      </button>
                    </li>
                  )}
                  {/* Collapsed, only the selected paused session stays listed under the row. */}
                  {rested
                    .filter(({ session }) => pausedOpen.has(repo.repo_root) || session.id === selected?.root)
                    .map(({ session }) => (
                      <PausedRow key={session.id} session={session} repo={repo.repo_root} route={route} navigate={navigate} refresh={refresh ?? noRefresh} cursor={cursor} setCursor={setCursor} onClose={closeRow} list={list} openUrl={openUrl ?? openExternal} />
                    ))}
                </ul>
              </div>
            );
          })
        )}
        {repos && repos.length > 0 && live.length === 0 && <p className="px-s1 text-xs text-ink-3">Nothing running. Start a session, or continue a recent one.</p>}
      </nav>
      </OutsideSessions>
      </div>
      </div>
      </div>
      </div>
      <div className="@container/foot shrink-0 border-t border-line" data-testid="sidebar-foot">
        <div className="flex min-w-0 flex-col items-center gap-1 whitespace-nowrap py-2 @[200px]/foot:h-[52px] @[200px]/foot:flex-row @[200px]/foot:py-0 @[200px]/foot:px-2" role="group" aria-label="Sidebar foot" data-testid="sidebar-foot-row">
          <AccountButton route={route} navigate={navigate} shown={shown} warning={warning} failed={usageError != null} checking={checkingUsage} />
          <PauseMarker />
          <span className="flex-1" />
          <TerminalToggle foot />
          <button type="button" className={`${FOOT_TOOL} ${railOpen ? "bg-here text-ink" : ""}`} aria-label="Settings" title="Settings" onClick={() => (railOpen ? back() : navigate({ screen: "settings", tab: visibleSettingsTab("notifications", chat) }))}>
            <SettingsToolIcon className={railOpen ? "" : "text-ink-3"} />
          </button>
        </div>
      </div>
    </aside>
  );
}
