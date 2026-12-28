/* Where the app is: one screen and what it shows. A session's view (the
   provider's own session, front and centre) carries the session's root
   agent id and its repo, as the sessions feed gave them (the goal is asked
   for with the repo, and a paused session's root is in no snapshot), plus
   which of its agents is selected and which sheet, if any, lies over its
   surface (an inbox item's). "new" is the calm
   empty state with the New session composer (where the app opens with no
   session to show); the Inbox lists everything waiting on a person, each
   row jumping to its session. The Library (designs, decisions and sources;
   the "knowledge" screen) opens from the sidebar foot's button and takes the
   sidebar for its own navigation. Agents (which model runs each kind of work,
   and the person's custom agents) and Settings (with Account and Usage among
   its tabs) are the pages behind the profile button's rail. There is
   no home board: the sidebar is the overview. */

import type { DocLink, PlanLink } from "./lib/deeplink";

export interface SessionRef {
  /* The session's root agent id. */
  root: string;
  /* The repo it belongs to (its root path). */
  repo: string;
}

/* What is open over the selected agent's surface: the session's "Review &
   open PR" (screens/Session/ReviewSheet), its one deliberate entry, once
   the engine says the session is ready for one. Nothing else ever lies
   over a session: what waits on the person is acted on from the Inbox's
   cards or in the agent's own terminal. */
/* What lies over a session's chat: the review sheet (an open PR's Review changes), the session's
   changes in the chat's place (the sidebar's Changes row), or one of its visuals in the chat's
   place (the header's Visuals, a brindle://visual/<id> link in the chat). */
export type SheetRef = { kind: "review" } | { kind: "changes" } | { kind: "visual"; id: string };

/* Media's views; Automation is a Settings tab, not a Media view. */
export type MediaView = "today" | "calendar" | "drafts" | "replies" | "launches" | "insights" | "sent" | "sources" | "accounts" | "setup" | "team" | "pause";

/* The Library's views: its designs ("docs"), and its Sources. */
export type KnowledgeView = "map" | "docs" | "imported" | "decisions" | "kept"
  // Team chat r2: the org's team rules, beside Decisions in the rail.
  | "rules";

/* The stages a design moves through, as the Library's sidebar lists them: "Needs you" (what
   waits on the person) first, then the five a design reaches in turn, the board's columns. */
export const LIBRARY_STAGES = [
  { id: "needs-you", label: "Needs you" },
  { id: "drafting", label: "Drafting" },
  { id: "in-review", label: "In review" },
  { id: "approved", label: "Approved" },
  { id: "building", label: "Building" },
  { id: "shipped", label: "Shipped" },
] as const;
export type LibraryStage = (typeof LIBRARY_STAGES)[number]["id"];

export type Route =
  /* `repo`: the project to start in (one just picked, as the first launch ends). `add`: a
     project to add first, from a finished practice run's Start your own: the folder picker
     ("open") or the clone form ("clone"). */
  | { screen: "new"; repo?: string; add?: "open" | "clone" }
  /* `session`: only what waits in that session (its root), from its bar's count. */
  | { screen: "inbox"; session?: string; workRequest?: string }
  /* The Library. `view`: the designs (the default) or one of its Sources; `stage`: the
     Stage row picked in its sidebar; `doc`: a library doc's id (opened in the reader) or an
     imported doc's number; `session`: only that session's docs (its root), from the
     session's goal panel; `from`: the session the person came from, for Back to session.
     `folder`: a folder picked in its sidebar (libraryStages.folderKey: scope and id); `repo`: a
     repo picked there (its root), its folders' designs; `design`: `doc` is a design, opened in
     the design reader (PlanReader's) before the list loads; `designRepo`: the project it opens
     on (a review card's: a question to the supervisor stays there). */
  | { screen: "knowledge"; view?: KnowledgeView; stage?: LibraryStage; folder?: string; repo?: string; doc?: number | string; section?: string; session?: string; from?: SessionRef; design?: boolean; designRepo?: string; archived?: boolean
      /* Team chat r2: `conv`, the channel whose board order the board shows and saves (opened from its
         header or a source); `card`, a board card to bring into view; `part`, a part of that card's plan,
         which opens the card at it (an Inbox notice's). */
      conv?: string; card?: string; part?: string; channelPlans?: string }
  /* A design someone else shared, by its Library doc id (from the Inbox's "Review requested" card):
     `title`, the card's; `repo`, the local project a question to the supervisor should stay in. */
  | { screen: "shared-design"; doc: string; title?: string; repo?: string; sessionRoot?: string; workRequest?: string; planOffer?: true; localPlan?: true }
  /* A plan opened from a brindle:// link (lib/deeplink.ts): `link`, null when it didn't parse;
     `from`, where Back goes. */
  | { screen: "plan-link"; link: PlanLink | null; from?: Route }
  | { screen: "doc-link"; link: DocLink; from?: Route }
  | { screen: "agents" }
  /* brindle Media (src/media), reachable only while its switch is on (media/enabled.ts). */
  | { screen: "media"; view?: MediaView; /* the post, reply, source or account a search opened */ item?: string }
  /* Settings, one place with tabs (settingsTab below). `tab`: the tab to open on;
     `section`: the tab it lives on, scrolled to on opening (a provider's problem opens
     Settings › Providers); `ask` counts the
     requests, so asking again while the page is open switches and scrolls again;
     `rule`: a permission rule to open in its editor,
     from the Inbox's permission items. */
  | { screen: "settings"; tab?: SettingsTab; section?: "providers" | "permissions" | "storage" | "integrations"; ask?: number; rule?: string; repo?: string }
  /* The older routes, kept: they open Settings on their tab. One repo's checks, rules and
     overrides of the person's settings (from its sidebar heading): the Project tab. */
  | { screen: "project-settings"; repo?: string }
  /* The plan, sign-in and spend (the sidebar's initials button): the Account tab; `section`
     "usage" (the sidebar's usage reading) the Usage tab. `org`: an org a brindle://org link
     named (lib/deeplink.ts), to switch to when that's safe or else offer. */
  | { screen: "account"; section?: "usage"; ask?: number; org?: string }
  /* Team chat (c1): a channel or a direct conversation; `thread`, a thread open beside it (its root's
     seq); `at`, a message to bring into view (a search hit). */
  | { screen: "chat"; conv: string; thread?: number; at?: number }
  | { screen: "channels" }
  /* Team chat (a3): a work request's page, with Accept, Reject and its exchange. */
  | { screen: "chat-request"; request: string }
  | ({
      screen: "session";
      agent?: string;
      sheet?: SheetRef;
      /* Opened from the acknowledgement of a new launch. */
      launched?: boolean;
    } & SessionRef);

/* Settings' tabs, in order: everything the person sets, behind the sidebar's account entry. */
export const SETTINGS_TABS = [
  // Team chat's notifications (card c2): first, shown while chat is on (SettingsRail).
  { id: "notifications", label: "Notifications" },
  { id: "account", label: "Account" },
  { id: "usage", label: "Usage" },
  { id: "general", label: "General" },
  { id: "automation", label: "Automation" },
  { id: "providers", label: "Workers & providers" },
  { id: "permissions", label: "Permissions" },
  { id: "format", label: "Plan format" },
  { id: "storage", label: "Storage" },
  { id: "privacy", label: "Privacy" },
  { id: "project", label: "Project" },
  { id: "organization", label: "Organization" },
  { id: "about", label: "About" },
] as const;
export type SettingsTab = (typeof SETTINGS_TABS)[number]["id"];

export function visibleSettingsTab(tab: SettingsTab, chat: boolean): SettingsTab {
  return tab === "notifications" && !chat ? "general" : tab;
}

/* The Settings tab a route opens on, the older Account and Project settings routes
   included; null for a route that isn't Settings. */
export function settingsTab(route: Route): SettingsTab | null {
  switch (route.screen) {
    case "account":
      return route.section === "usage" ? "usage" : "account";
    case "project-settings":
      return "project";
    case "settings":
      // Integrations is a section of General, not a tab of its own.
      return route.tab ?? (route.section === "integrations" ? "general" : route.section) ?? "general";
    default:
      return null;
  }
}

/* The full screen the profile button's rail also opens, beside Settings' tabs. */
export type RailPage = "agents";
export function railPage(route: Route): RailPage | null {
  return route.screen === "agents" ? route.screen : null;
}

/* Whether the sidebar shows the profile rail (Settings' tabs and Agents). */
export const inProfileRail = (route: Route): boolean => settingsTab(route) !== null || railPage(route) !== null;

/* Whether the sidebar shows the Library's navigation. */
export const inLibrary = (route: Route): boolean => route.screen === "knowledge";

/* The view a Library route opens on: its own, else Imported docs for an imported doc's
   number, else the designs. */
export const libraryView = (route: Extract<Route, { screen: "knowledge" }>): KnowledgeView =>
  route.view ?? (typeof route.doc === "number" ? "imported" : "docs");

/* Whether the sidebar is swapped for a rail (the profile's or the Library's, each with its
   "← Sessions"), and Esc goes back to the page before it. */
export const inRail = (route: Route): boolean => inProfileRail(route) || inLibrary(route);

/* Where the app lands before it knows its sessions: the empty state. */
export const HOME: Route = { screen: "new" };

/* The session a route belongs to, if any. */
export const routeSession = (route: Route): SessionRef | null =>
  "root" in route ? { root: route.root, repo: route.repo } : null;

/* The same place in the app: the same screen, and for a session, the same session. */
export const sameRoute = (a: Route, b: Route): boolean =>
  a.screen === b.screen && routeSession(a)?.root === routeSession(b)?.root;

/* Whether a page remembered to go back to is still there: a conversation still listed, a session still
   listed. Every other page always is. */
export function pageThere(route: Route, convs: Record<string, unknown>, listed: (ref: SessionRef) => boolean): boolean {
  if (route.screen === "chat") return !!convs[route.conv];
  if (route.screen === "session") return listed(route);
  return true;
}

/* An imported doc's own page (screens/Knowledge/IndexedDocument), not one of the Library's views. */
const indexedDoc = (route: Route): boolean => route.screen === "knowledge" && typeof route.doc === "number" && !!route.repo;

/* What opens over another page, which Back returns to: Settings (with Agents), the Library, or a
   reader (a plan or a doc). `key`: the same reader again, which replaces itself; a link opened from
   a link's reader counts as the same. Null for the places' own pages. */
export function overlay(route: Route): { kind: "settings" | "library" | "reader"; key: string } | null {
  if (inProfileRail(route)) return { kind: "settings", key: "settings" };
  if (route.screen === "knowledge") {
    return indexedDoc(route) ? { kind: "reader", key: JSON.stringify([route.repo, route.doc]) } : { kind: "library", key: "library" };
  }
  if (route.screen === "shared-design") return { kind: "reader", key: route.doc };
  if (route.screen === "plan-link" || route.screen === "doc-link") return { kind: "reader", key: "link" };
  return null;
}

/* What the Library reopens on: the view it was left on, without what one visit asked for (a doc, a
   session's plans, a card). */
export function libraryPage(route: Route): Route | null {
  if (route.screen !== "knowledge" || indexedDoc(route)) return null;
  const { view, stage, folder, repo, archived, channelPlans } = route;
  return { screen: "knowledge", view, stage, folder, repo, archived, channelPlans };
}

/* A page as Back's label names it. */
export function placeName(route: Route, convs: Record<string, { type?: string; name?: string } | undefined>): string {
  if (inProfileRail(route)) return "Settings";
  if (indexedDoc(route) || route.screen === "doc-link") return "Doc";
  switch (route.screen) {
    case "inbox": return "Inbox";
    case "chat": {
      const conv = convs[route.conv];
      return conv?.type === "channel" && conv.name ? `# ${conv.name}` : "Chat";
    }
    case "channels": case "chat-request": return "Chat";
    case "knowledge": return "Library";
    case "shared-design": case "plan-link": return "Plan";
    case "media": return "Encore";
    default: return "Sessions";
  }
}

/* The chat opened last, kept so the chat's place reopens it, after a restart too. */
export const LAST_CHAT_KEY = "brindle.chat.last";

export function readLastChat(): string | null {
  try {
    return localStorage.getItem(LAST_CHAT_KEY);
  } catch {
    return null;
  }
}

export function writeLastChat(conv: string): void {
  try {
    localStorage.setItem(LAST_CHAT_KEY, conv);
  } catch {
    // No storage: the next launch opens on the first channel.
  }
}

/* The session the app opened last, kept so the next launch opens on it. */
export const LAST_SESSION_KEY = "brindle.session.last";

export function readLastSession(): SessionRef | null {
  try {
    const raw = localStorage.getItem(LAST_SESSION_KEY);
    if (!raw) return null;
    const got = JSON.parse(raw) as Partial<SessionRef>;
    return typeof got.root === "string" && typeof got.repo === "string" ? { root: got.root, repo: got.repo } : null;
  } catch {
    return null;
  }
}

export function writeLastSession(ref: SessionRef): void {
  try {
    localStorage.setItem(LAST_SESSION_KEY, JSON.stringify(ref));
  } catch {
    // No storage: the next launch opens on the first live session.
  }
}
