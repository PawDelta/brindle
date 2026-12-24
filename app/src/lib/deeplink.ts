/* brindle:// links from outside the app: a shared plan's "Open in brindle" on its web page
   (plans.pawdelta.com). The shell (src-tauri/src/deep_links.rs) registers the scheme, keeps each
   link it is opened with and nudges the page; this side checks each link and opens what it names.
   The URL format is docs/deep-links.md.

     brindle://plan/b/<token>                    a Pro account's own plan
     brindle://plan/<org>/<plan>/<token>         a plan an org holds
     brindle://plan/<org>/<team>/<plan>/<token>  one whose link is kept to a team
     brindle://org/<org id>                      an org the account may have joined (the website's
                                                 welcome page): Settings › Account switches to it when
                                                 that's safe, else offers it (brindle.pro.team_seat)
     brindle://doc/<doc id>[?org=<org id>]       a Library design, with an explicit switch if needed
     brindle://inbox[?session=<root id>]         the Inbox, only that session's items with one (a
                                                 click on a Windows notification, src-tauri notifications.rs)
     brindle://chat/<org>/<conv>[?seq=&root=]    a Team chat message (a click on its notification)

   As on the web, the token alone opens the plan: the other segments are slugs for people to read
   and are never sent anywhere. The plan is read through the link as the account signed in
   (screens/Session/Visuals/SharedLinkReader), so the link's own checks decide what opens, the same
   as for its web page. A link is only ever parsed: nothing in it is run, fetched or followed. A
   malformed link to a supported destination opens the "couldn't open this link" page. */

import { useCallback, useEffect, useRef } from "react";
import type { Route } from "../routes";
import type { ChatState } from "../store/chat";
import { verifiedChatAccount } from "../store/chatAccount";

/* A plan a link names. `org`, `team` and `plan`: the link's slugs, for reading only. */
export interface PlanLink {
  kind: "plan";
  token: string;
  org: string | null;
  team: string | null;
  plan: string | null;
}

/* An org a link names (the website's "Switch to <Team> in brindle"): brindle://org/<org id>. */
export interface OrgLink {
  kind: "org";
  org: string;
}

export interface DocLink {
  kind: "doc";
  doc: string;
  org: string | null;
}

export type DeepLink = PlanLink | OrgLink | DocLink;

const PREFIX = "brindle://plan/";
const ORG_PREFIX = "brindle://org/";
const DOC_PREFIX = "brindle://doc/";
const MEDIA_CONNECT_LINK = "brindle://media/connect";
/* An org id, as the engine takes one (brindle.pro.auth ORG_ID_RE). */
const ORG_ID = /^[A-Za-z0-9_-]{1,64}(?![\s\S])/;
/* A Library design id (brindle.pro.shared_reader.DOC_ID). */
const DOC_ID = /^[A-Za-z0-9_-]{1,128}(?![\s\S])/;
/* The longest link looked at: a plan link is well under it (the shell keeps none longer). */
const MAX_LENGTH = 512;
/* A share link's token: dsl_ and 43 URL-safe characters (256 bits). */
const TOKEN = /^dsl_[A-Za-z0-9_-]{43}$/;
/* A slug: letters, digits, - and _, as the plans host's own paths. No dot, slash, %, ? or #. */
const SLUG = /^[A-Za-z0-9_-]{1,100}$/;

/* The org a brindle://org/<id> link names, or null for anything else (another segment, a query or
   fragment, an escaped character: anything that isn't an org id). */
export function parseOrgLink(raw: unknown): OrgLink | null {
  if (typeof raw !== "string" || raw.length > MAX_LENGTH || !raw.startsWith(ORG_PREFIX)) return null;
  // Some systems hand a link over with a slash added.
  const org = raw.slice(ORG_PREFIX.length).replace(/\/$/, "");
  return ORG_ID.test(org) ? { kind: "org", org } : null;
}

function parseDocLink(raw: unknown): DocLink | null {
  if (typeof raw !== "string" || raw.length > MAX_LENGTH || !raw.startsWith(DOC_PREFIX)) return null;
  const [doc, query, extra] = raw.slice(DOC_PREFIX.length).split("?");
  if (extra !== undefined || !DOC_ID.test(doc)) return null;
  if (query === undefined) return { kind: "doc", doc, org: null };
  if (!query.startsWith("org=")) return null;
  const org = query.slice("org=".length);
  return ORG_ID.test(org) ? { kind: "doc", doc, org } : null;
}

/* The plan a brindle:// link names, or null for anything else (another scheme, another kind of
   link, a query or fragment, an escaped character, a malformed token). */
export function parseDeepLink(raw: unknown): PlanLink | null {
  if (typeof raw !== "string" || raw.length > MAX_LENGTH || !raw.startsWith(PREFIX)) return null;
  // Some systems hand a link over with a slash added.
  const rest = raw.slice(PREFIX.length).replace(/\/$/, "");
  const parts = rest.split("/");
  if (parts.length < 2 || parts.length > 4 || !parts.every((p) => SLUG.test(p))) return null;
  const token = parts[parts.length - 1];
  if (!TOKEN.test(token)) return null;
  if (parts.length === 2) return parts[0] === "b" ? { kind: "plan", token, org: null, team: null, plan: null } : null;
  const [org, ...named] = parts.slice(0, -1);
  const plan = named[named.length - 1];
  return { kind: "plan", token, org, team: named.length === 2 ? named[0] : null, plan };
}

const INBOX_LINK = "brindle://inbox";
/* A session's root id: an agent id. */
const SESSION_ID = /^[A-Za-z0-9_-]{1,64}(?![\s\S])/;

/* The Inbox a brindle://inbox link opens: the session it names (null for all), or null for anything else. */
function parseInboxLink(raw: unknown): { session: string | null } | null {
  if (typeof raw !== "string" || raw.length > MAX_LENGTH) return null;
  const link = raw.replace(/\/$/, "");
  if (link === INBOX_LINK) return { session: null };
  if (!link.startsWith(`${INBOX_LINK}?session=`)) return null;
  const session = link.slice(`${INBOX_LINK}?session=`.length);
  return SESSION_ID.test(session) ? { session } : null;
}

/* A Team chat message. `root`: the thread it is in, and `seq` then numbers it in that thread. */
export interface ChatTarget {
  org: string;
  conv: string;
  seq?: number;
  root?: number;
}

export const CHAT_PREFIX = "brindle://chat/";
const CHAT_LINK = /^brindle:\/\/chat\/([A-Za-z0-9_-]{1,64})\/([A-Za-z0-9_-]{1,64})(?:\?((?:seq|root)=[1-9]\d{0,14}(?:&(?:seq|root)=[1-9]\d{0,14})?))?(?![\s\S])/;

export function chatLink({ org, conv, seq, root }: ChatTarget): string {
  const query = [seq ? `seq=${seq}` : "", root ? `root=${root}` : ""].filter(Boolean).join("&");
  return `${CHAT_PREFIX}${org}/${conv}${query ? `?${query}` : ""}`;
}

/* Where a chat link goes, or null to stay put: a malformed one, or one of an account not signed in.
   A conversation this account doesn't hold (never joined, left, removed) goes to the Inbox. */
export function chatRoute(raw: unknown, chat: ChatState): Route | null {
  if (typeof raw !== "string" || raw.length > MAX_LENGTH) return null;
  const match = CHAT_LINK.exec(raw);
  if (!match) return null;
  const [, org, conv, query = ""] = match;
  if (verifiedChatAccount(chat)?.org !== org) return null;
  if (!Object.hasOwn(chat.convs, conv)) return { screen: "inbox" };
  const at = new URLSearchParams(query);
  return { screen: "chat", conv, ...(at.has("root") ? { thread: Number(at.get("root")) } : {}),
    ...(at.has("seq") ? { at: Number(at.get("seq")) } : {}) };
}

let orgLinks = 0;

/* Where a link opens: an org link, Settings › Account, which switches to that team when it's safe
   and otherwise offers it (`ask` counts the links, so the same one followed again acts again); a
   plan or document link, its reader; anything else (null), the page that says the link couldn't be
   opened. `from`: where Back goes. */
export function deepLinkRoute(raw: unknown, from: Route | null): Route {
  const org = parseOrgLink(raw);
  if (org) return { screen: "account", org: org.org, ask: ++orgLinks };
  const inbox = parseInboxLink(raw);
  if (inbox) return inbox.session ? { screen: "inbox", session: inbox.session } : { screen: "inbox" };
  // From one link's page to the next: Back still goes to where the person was before either.
  const back = from?.screen === "plan-link" || from?.screen === "doc-link" ? from.from : from ?? undefined;
  const doc = parseDocLink(raw);
  if (doc) return { screen: "doc-link", link: doc, from: back };
  return { screen: "plan-link", link: parseDeepLink(raw), from: back };
}

/* The shell's links (api/tauri.ts): `take` empties its queue; `subscribe` hears that links are
   waiting, and resolves once it is listening. */
export interface DeepLinkSource {
  take(): Promise<string[]>;
  subscribe(nudge: () => void): Promise<unknown>;
}

function handleMediaConnectLink(raw: string): boolean {
  // OAuth completion is wired when hosted account connection ships.
  return raw === MEDIA_CONNECT_LINK || raw.startsWith(`${MEDIA_CONNECT_LINK}?`);
}

/* The app's one owner of the shell's links, for as long as the page lives: it listens once, and
   only then takes what is queued (a link that came while it was starting to listen is in that
   take). What it takes waits here until a screen can open it, so a screen that goes and comes
   back (a sign-out, React running an effect twice) loses none. */
export class DeepLinkInbox {
  private waiting: string[] = [];
  private consumer: ((raw: string) => void) | null = null;
  private started = false;

  constructor(private readonly source: DeepLinkSource) {}

  /* A link from the page itself (a click on one of its notifications), opened like the shell's. */
  push(raw: string) {
    this.waiting.push(raw);
    this.flush();
  }

  /* `open` gets every link waiting and each one after, until the returned function detaches it. */
  attach(open: (raw: string) => void): () => void {
    this.consumer = open;
    if (!this.started) {
      this.started = true;
      const drain = () => void this.take();
      this.source.subscribe(drain).then(drain, drain);
    }
    this.flush();
    return () => {
      if (this.consumer === open) this.consumer = null;
    };
  }

  private async take() {
    let links: string[];
    try {
      links = await this.source.take();
    } catch {
      return;
    }
    this.waiting.push(...links);
    this.flush();
  }

  private flush() {
    while (this.consumer && this.waiting.length > 0) this.consumer(this.waiting.shift()!);
  }
}

/* Open every link the app is given, now and as they come: one from a cold start or from before a
   sign-in waits until this runs. A chat link also waits until the account is verified (`changes` hears
   the chat state change): the newest one, checked then as it would be now. Returns what drops a waiting
   one, for the app to call when the person goes somewhere else. */
export function useDeepLinks(inbox: DeepLinkInbox | undefined, navigate: (to: Route) => void, current: () => Route | null, chat: () => ChatState,
  changes: (changed: () => void) => () => void = () => () => {}) {
  const latest = useRef({ navigate, current, chat, changes });
  latest.current = { navigate, current, chat, changes };
  const held = useRef<string | null>(null);
  const openHeld = useCallback(() => {
    const raw = held.current;
    if (raw === null) return;
    const state = latest.current.chat();
    // Still starting or reconnecting. Chat off, or not on this server, drops it below.
    if (!verifiedChatAccount(state) && !state.whyOff && state.link !== "unavailable") return;
    held.current = null;
    const to = chatRoute(raw, state);
    if (to) latest.current.navigate(to);
  }, []);
  useEffect(() => latest.current.changes(openHeld), [openHeld]);
  useEffect(() => inbox?.attach((raw) => {
    if (handleMediaConnectLink(raw)) return;
    if (raw.startsWith(CHAT_PREFIX)) {
      held.current = raw;
      openHeld();
      return;
    }
    // `brindle app` on Linux uses a bare URL to bring the app forward. Session visual links
    // belong to the session's chat. Only destinations handled here get a page of their own.
    if (!/^brindle:\/\/(?:plan|doc|org|inbox)(?:[/?#]|$)/.test(raw)) return;
    // Asked for since: a chat link still waiting must not take the screen from it later.
    held.current = null;
    latest.current.navigate(deepLinkRoute(raw, latest.current.current()));
  }), [inbox, openHeld]);
  return useCallback(() => { held.current = null; }, []);
}
