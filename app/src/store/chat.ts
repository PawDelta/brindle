/* The chat slice of the app's store (docs/design/team-chat/spec.md, section 5.7): card c1,
   with c2's read markers and counts. `AppState` gains `chat: ChatState` and `reduce` passes every
   action to `reduceChat` (c1's change to store.ts).

   The DTO interfaces below are the daemon's chat DTOs of section 5.6, as src/brindle/service/dto.py
   defines them (and app/src/api/schema.ts generates them); these copies keep the narrower kinds the
   screens switch on. A kind the server adds later arrives as a string the screens show generically. */

import type { StreamMessage } from "../api/events";
import { chatChanged } from "../api/events";
import type { ChatLibraryReviewDTO } from "../api/schema";
import type { AppStore } from "./store";

// -- the daemon's chat DTOs (section 5.6) ----------------------------------------------------------

/** A member to add: a person or a team (r1). The server's other kinds (`role`, `author`) are never
    asked for from here; where the server sends one, it is shown generically. */
export interface Who {
  kind: "person" | "team";
  id: string;
}

/** Who wrote a message: server.md's `By`. */
export interface ChatBy {
  kind: "person" | "supervisor" | "agent" | "slack" | "brindle" | (string & {});   // any other: shown generically
  sub?: string;
  device?: string;
  session?: string;
  handle?: string;
  name?: string;
}

export interface ChatMeDTO {
  sub?: string;
  handle?: string;
  name?: string;
  photo?: string | number | null;
  notify?: "all" | "mentions" | "nothing";
  pause_until?: number | null;
  told_notify?: "always" | "asked";
}

export interface ChatConvLinkDTO {
  address: string;
  repo_root?: string;
}

export interface ChatConvDTO {
  conv: string;
  type?: string;
  visibility?: "open" | "private";
  name?: string;
  topic?: string;
  state?: "active" | "archived";
  head?: number;
  floor?: number;
  read_seq?: number;
  mentions?: number;
  muted?: boolean;
  joined_at?: number;
  ended_at?: number | null;
  links?: ChatConvLinkDTO[];
  slack?: boolean;
  slack_channel?: { id: string; name?: string | null } | null;   // b2: the linked Slack channel
  version?: number | null;                   // the version a change names (if_version), once known
  unread?: boolean;
  unread_messages?: number | null;           // by someone else, past read_seq; a minimum while `behind`
  behind?: boolean;
  company?: boolean;                         // the organization's company channel: everyone is in it
}

export interface ChatStateDTO {
  on: boolean;
  why_off?: string | null;
  was_on?: boolean;
  link?: "live" | "connecting" | "offline" | "unavailable";
  org?: string;
  me?: ChatMeDTO;
  settings?: Record<string, unknown>;
  conversations?: ChatConvDTO[];
  /* What the server supports ("l1", "brindle"); absent from an older one. */
  features?: string[];
}

/* Where @brindle's answer came from. Plans and messages use `linked` to express the reader's access.
   A `web` source carries its URL in `id` and site name in `detail`. Unknown kinds are ignored. */
export interface ChatSourceDTO {
  kind: string;
  id: string;
  title: string;
  detail?: string | null;
  linked?: boolean;
}

export interface ChatFileDTO {
  file: string;
  name?: string;
  type?: string;
  size?: number;
  state?: "queued" | "sent" | "refused";
  masked?: boolean;
}

export interface ChatLibraryLinkDTO {
  doc: string;
  title?: string;
  kind?: string;
  stage?: string;
  access?: boolean;
  summary?: string | null;
  author?: string | null;
  builder?: string | null;
  parts_built?: number | null;
  parts_total?: number | null;
}

export interface ChatMention {
  handle: string;
  sub: string;
  session?: string;
  tag?: string;
}

export interface ChatNotice {
  /* `owner_not_member` is only on messages kept from when a session could be mentioned: it offers nothing. */
  type: "not_member" | "owner_not_member";
  sub?: string;
  handle?: string;
  offer?: "add";
  sees_history?: boolean;
}

/* Where the person a message is addressed to passed it (UC-23): one of their sessions, and how. */
export interface ChatPassed {
  handle: string;
  tag?: string | null;
  session: string;
  as: "information" | "instruction";
  at?: number;
}

export interface ChatReaction {
  emoji: string;
  count: number;
  me: boolean;
  subs: string[];
}

export function withOwnReaction(reactions: ChatReaction[], emoji: string, sub: string, on: boolean): ChatReaction[] {
  const reaction = reactions.find((item) => item.emoji === emoji);
  if ((reaction?.me ?? false) === on) return reactions;
  if (!reaction) return [...reactions, { emoji, count: 1, me: true, subs: [sub] }];
  const count = reaction.count + (on ? 1 : -1);
  const subs = on ? [...reaction.subs, sub] : reaction.subs.filter((person) => person !== sub);
  return reactions.flatMap((item) => item !== reaction ? [item] : count > 0 ? [{ emoji, count, subs, me: on }] : []);
}

export interface ChatPostDTO {
  passed?: ChatPassed[];
  id?: string;
  seq: number;
  root?: number | null;
  at?: number;
  by?: ChatBy;
  to?: { sub?: string; session?: string; here?: boolean }[];
  text?: string;
  kind?: string;
  mentions?: ChatMention[];
  session?: { id?: string; tag?: string; goal?: string } | null;
  files?: ChatFileDTO[];
  library?: ChatLibraryLinkDTO[];
  replies?: number;
  last_reply_at?: number | null;
  edited_at?: number | null;
  reactions?: ChatReaction[];
  deleted?: boolean;
  via?: string | null;
  sources?: ChatSourceDTO[];                 // @brindle's answers
  request?: string | null;
  client_id?: string | null;                 // the idempotency key, echoed to the message's sender
  mine?: boolean;
  notices?: ChatNotice[];
  /* r2: a `suggestion` message's rule: the suggestion's id, the rule's text, the repository address, and on how
     many branches (`branches`) and by whom (`people`) the finding was seen. */
  rule?: ChatRuleSuggestion | null;
}

export interface ChatRuleSuggestion {
  suggestion?: string;
  text?: string;
  repo?: string;
  branches?: number;
  /* The names of the people the finding was seen by (current servers), or only how many (older ones). */
  people?: string[] | number;
  /* An outside agent's proposal (server.md, "The propose body per area"): the request id that decides it, its
     area, the agent's name, and for a rule its scope, for a Library item what it is and its title. The text is
     the agent's own words. */
  proposal?: string;
  area?: "library" | "rules" | "learnings";
  proposed_by?: string;
  scope?: "repo" | "channel" | "org";
  what?: "document" | "decision" | "backlog_item";
  title?: string;
  why?: string;
  untrusted?: boolean;
}

export type { ChatProposalDTO } from "../api/schema";

export interface ChatPendingDTO {
  client_id: string;
  conv?: string;
  root?: number | null;
  text?: string;
  state?: "waiting" | "refused";
  code?: string | null;
  at?: number;
  operation?: "post" | "edit" | "delete" | "request";    // absent: a post
  seq?: number | null;                       // the message an edit or a delete is for
}

export type ChatPostResult = ChatPendingDTO | { client_id: string; conv: string; state: "sent" };

export interface ChatPageDTO {
  messages?: ChatPostDTO[];
  pending?: ChatPendingDTO[];
  more?: boolean;
  have?: number;
  head?: number;
  floor?: number;
  stale?: boolean;                           // a thread the server could not be asked about just now
}

export interface ChatSendDTO {
  text: string;
  client_id: string;
  root?: number | null;
  mentions?: ChatMention[];
  here?: boolean;
  files?: string[];
  library?: string | null;
  expects_answer?: boolean;
}

export interface ChatPrincipalDTO {
  kind?: "person" | "team";
  sub?: string;
  handle?: string;
  name?: string;
  member?: boolean;
  photo?: string | number | null;
  size?: number;          // a team's people
  ai?: boolean;           // @brindle
}

export interface ChatMemberDTO extends ChatPrincipalDTO {
  presence?: "active" | "away" | null;      // null or missing: not known (an older server, a former member)
  added_by?: string | null;                 // the sub of whoever added them, or "brindle"
  can_open_plan?: boolean;
  can_take_plan?: boolean;
  can_take_part?: boolean;
}

/* A checkout on this machine and its chat address (host/owner/name; null: it has none), from GET
   /chat/repos (UC-70). */
export interface ChatRepoDTO {
  repo_root: string;
  address: string | null;
}

/* The search bar's filters (UC-15), as `GET /v1/chat/search` takes them: the channel, the sender's
   sub, a date range in epoch seconds (`after` inclusive) and replies in threads only or none. */
export interface ChatSearchFilters {
  conv?: string;
  sender?: string;
  after?: number;
  before?: number;
  thread?: "only" | "none";
}

export interface ChatHitDTO {
  conv?: string;
  seq?: number;
  root?: number | null;
  snippet?: string;
  at?: number;
  by?: ChatBy;
}

export interface ChatSessionDTO {
  root_id?: string;
  /* The person's stored switch; it holds whether or not the session is offered now (`offered`). */
  private?: boolean;
  offered?: boolean;
  /* The delete of a private session's already uploaded log: waiting (queued, goes when the server answers) or
     unconfirmed (not known to be queued, or refused: switching private again repeats it). */
  log_delete?: "waiting" | "unconfirmed" | null;
  conv?: string;
  state?: string;
  request?: string | null;
  preset?: string | null;
}

export interface ChatOrderDTO {
  columns?: { drafting?: string[]; in_review?: string[]; approved?: string[] };
  version?: number;
  changed_by?: string;
  changed_at?: number;
}

/* A thread the person follows (GET /v1/chat/threads): `conv_name` is "" for a direct conversation. */
export interface ChatFollowedThread {
  conv: string;
  conv_name: string;
  root: number;
  excerpt: string;
  replies: number;
  last_reply_at?: number | null;
}

export interface ChatRequestDTO {
  request: string;
  kind?: "work" | "proposal";
  state?: string;
  from?: ChatBy;
  to?: { sub: string; name?: string | null; handle?: string | null };
  conv?: string;
  seq?: number;
  title?: string;
  text?: string;
  about?: { plan?: string; parts?: string[]; branch?: string; session?: string; repo?: string };
  allow?: { write_files?: boolean };
  preset?: string | null;
  created_at?: number;
  waited?: number;
  open_question?: boolean;
  exchange?: { at: number; by: ChatBy; type: string; text?: string }[];
  version?: number;
  mine?: "assignee" | "sender" | null;
  pending_decision?: "accept" | "reject" | null;
  refused_action?: string | null;            // this account's act the server refused, and why
  refused_code?: string | null;
  refused_detail?: string | null;
  actions?: string[];
  session?: string | null;
  via?: string | null;                       // "brindle": it passed the request on
  offer?: "plan" | "part" | null;            // a plan, or parts of one (about.parts), to take over
}

export type ChatGrantLevel = "none" | "read" | "propose";

/* server.md's Grants: a scope left out is none. */
export interface ChatGrantsDTO {
  channels?: string[];
  chat?: boolean;
  work_requests?: boolean;
  library?: ChatGrantLevel;
  rules?: ChatGrantLevel;
  learnings?: ChatGrantLevel;
}

export interface ChatAgentDTO {
  agent: string;
  name?: string;
  grants?: ChatGrantsDTO;
  callback_url?: string | null;
  created_by?: string | null;
  created_at?: number | null;
  last_used_at?: number | null;
  version?: number | null;
  token?: string | null;      // only in the answer that made it, once
}

/* What accept or reject answers (a3): `pending` when the server could not be reached. */
export interface ChatActedDTO {
  request: ChatRequestDTO;
  session?: string | null;
  provider?: string | null;
  pending?: boolean;
}

// -- the slice (section 5.7) -----------------------------------------------------------------------

export interface ChatWindow {
  messages: ChatPostDTO[];                // ascending by seq, no duplicates
  pending: ChatPendingDTO[];
  oldest: number;
  newest: number;
  more: boolean;
  loaded: boolean;                           // the initial read completed, even if no rows remain
  stale: boolean;                            // a chat.changed named this window since its last read
  asked: number;                             // the newest seq a read in flight will cover
  named: number;                             // the newest seq a chat.changed named for it
  watermark: number;                         // the newest event (a message, an edit, a delete) a read of the foot covered
  head?: number;                             // the remote log head from the latest read of the foot
  opened: number;                           // which opening this is (ChatState.opened when chat_open made it)
  unconfirmed: boolean;                      // a thread the server could not be asked about (ChatPageDTO.stale)
  /* The rows the person asked for, as inclusive seq ranges, ascending: an older page, a search hit, a fill of a
     gap. They stay however many rows arrive after them; the other rows, the live tail, are held to a bound. */
  held: [number, number][];
  /* Gaps, ascending: after each of these seqs (a row shown) rows are missing up to the next row shown. */
  gaps: number[];
  /* Opened from a kept copy (ChatState.kept) and not read since: the rows are shown, but the read mark stays put. */
  restored?: boolean;
}

/* The people of a conversation as last read, shown by name while they are read again. Never grounds to allow
   an action: every action asks the server. */
export interface ChatDirectory {
  rows: ReadonlyMap<string, ChatPrincipalDTO>;
  memberCount?: number;
  memberKey?: string;
}

/* A linked Library doc's card as last answered, shown while it is read again. A picture only: opening the doc
   goes through the normal access check, and a locked answer carries nothing but the title and kind. */
export interface ChatCard {
  link: ChatLibraryLinkDTO;
  review?: ChatLibraryReviewDTO | null;
}

/* How many windows are kept after their screens close, and the most rows each keeps. */
export const KEPT = 8;
const KEPT_ROWS = 50;

/** Whether `seq` is a row the person asked for (ChatWindow.held). */
export function isHeld(w: Pick<ChatWindow, "held">, seq: number): boolean {
  return w.held.some(([from, to]) => from <= seq && seq <= to);
}

/** The gap `seq` falls in: the seq shown before it, if rows between that and the next row shown are missing. */
export function gapAt(w: ChatWindow, seq: number): number | undefined {
  return w.gaps.find((g) => g < seq && seq < (w.messages.find((m) => m.seq > g)?.seq ?? Infinity));
}

function withHeld(held: [number, number][], from: number, to: number): [number, number][] {
  const out: [number, number][] = [];
  for (const [a, b] of [...held, [from, to] as [number, number]].sort((x, y) => x[0] - y[0])) {
    const last = out[out.length - 1];
    if (last && a <= last[1] + 1) last[1] = Math.max(last[1], b);
    else out.push([a, b]);
  }
  return out;
}

export interface ChatState {
  stateRead: "pending" | "ready" | "failed";
  on: boolean;
  whyOff: string | null;
  /** Off, and this computer held this organization's Team chat before. */
  wasOn?: boolean;
  link: "live" | "connecting" | "offline" | "unavailable";
  org: string | null;
  me: ChatMeDTO | null;
  settings: Record<string, unknown> | null;
  features: readonly string[];               // what the server supports (ChatStateDTO.features)
  convs: Record<string, ChatConvDTO>;        // by conv id
  removed: ReadonlyMap<string, ReadonlySet<string>>; // confirmed losses by org, even before the first GET
  rejoins: ReadonlyMap<string, number>; // membership generation per conversation within this account
  order: string[];                           // sidebar order: channels by name, then DMs by newest
  open: Record<string, ChatWindow>;          // conversations with a loaded window, by conv id
  threads: Record<string, ChatWindow>;       // by `${conv}:${root}`
  /* Windows whose screens closed, by the same keys as `open` and `threads`, oldest first (at most KEPT). No screen
     or read sees one until chat_open moves it back. Dropped with their account, their membership and lost rows. */
  kept: Record<string, ChatWindow>;
  directory: Record<string, ChatDirectory>;  // by conv id, under the same rules as `kept`
  cards: Record<string, ChatCard>;           // by `${conv}:${doc}`, under the same rules as `kept`
  threadReads: Record<string, number>;       // highest read thread_seq by `${conv}:${root}`
  gen: number;                               // bumped on sign-out, org switch and chat off
  opened: number;                            // windows opened so far: each new window's `opened`
  reread: number;                            // bumped when GET /v1/chat should be read again (Chat/useChat.ts)
  swept: number;                             // bumped when cached rows may be gone (a retention sweep, a lost-events resnapshot)
  avatarRevision: number;                    // profile or connection state changed
  libraryDelivery: number;
  delivery: number;                          // an outbox row of some conversation changed
  here: readonly ChatHere[];                 // the newest @here messages heard live, for their notifications
}

/* A new message sent with @here, as the daemon said it (no Inbox row carries it). `seq` is the channel
   log's; a reply also has its thread's `root` and its `reply` sequence there. `at`: when it was sent. */
export interface ChatHere {
  conv: string;
  seq: number;
  root?: number;
  reply?: number;
  at: number;
}

/* `chat_open` makes an empty window, brings back a kept one, or keeps the one already open (and the reads in
   flight for it); the screen then reads it and sends `chat_page` with that window's `opened`. A page whose
   window has since been closed (left, or another thread opened), or closed and opened again, is dropped. */
export type ChatAction =
  | { type: "chat_state"; state: ChatStateDTO }
  | { type: "chat_state_failed" }
  | { type: "chat_conv"; conv: string; row: ChatConvDTO | null }
  | { type: "chat_open"; conv: string; root?: number }
  | { type: "chat_reaction"; conv: string; root?: number; opened: number; base: ChatPostDTO;
      reactions: ChatReaction[]; emoji: string; sub: string; on: boolean }
  | { type: "chat_page"; conv: string; root?: number; page: ChatPageDTO; gen: number; asked: number; opened: number; changed?: boolean;
      /* The newest event the daemon had cached when it answered a read that reached the foot of the log (not
         an older page): events are not all rows, so this can be past the window's newest message. */
      through?: number;
      /* The page is the log's newest rows, read in place of a gap too long to load: they replace the live tail. */
      replace?: boolean;
      /* The page is read after this gap (one of ChatWindow.gaps), into the rows the person asked to see. */
      fill?: number;
      /* A read of the foot keeps at most this many rows of the live tail, the newest. */
      keep?: number }
  /* A row shown that the person picked (a search hit): held, so the live tail's bound never drops it. */
  | { type: "chat_hold"; conv: string; root?: number; opened: number; seq: number }
  | { type: "chat_close"; conv: string; root?: number }
  /* `swept`: ChatState.swept when the rows were read. */
  | ({ type: "chat_directory"; conv: string; gen: number; swept: number; membership: number | undefined } & ChatDirectory)
  /* No `card`: the answer vouches for none. Then, and when it is locked, no other conversation keeps the doc's
     card either. */
  | { type: "chat_card"; conv: string; doc: string; gen: number; swept: number; membership: number | undefined; card?: ChatCard }
  | { type: "chat_pending"; pending: ChatPendingDTO; mode?: "insert" | "resend" | "discard" }
  | { type: "chat_read"; conv: string; read_seq: number; mentions: number; root?: number; head?: number; unread?: boolean; unread_messages?: number | null; behind?: boolean }
  | { type: "chat_me"; me: ChatMeDTO };

export const initialChat: ChatState = {
  stateRead: "pending", on: false, whyOff: null, link: "offline", org: null, me: null, settings: null,
  features: [], convs: {}, removed: new Map(), rejoins: new Map(), order: [], open: {}, threads: {}, kept: {}, directory: {}, cards: {}, threadReads: {}, gen: 0, opened: 0, reread: 0, swept: 0, avatarRevision: 0, libraryDelivery: 0, delivery: 0, here: [],
};

const CHAT_ACTIONS = new Set(["chat_state", "chat_state_failed", "chat_conv", "chat_open", "chat_page", "chat_reaction", "chat_hold", "chat_close", "chat_pending",
  "chat_read", "chat_me", "chat_directory", "chat_card"]);

export function isChatAction(action: { type: string }): action is ChatAction {
  return CHAT_ACTIONS.has(action.type);
}

// -- selectors -------------------------------------------------------------------------------------

export function threadKey(conv: string, root: number): string {
  return `${conv}:${root}`;
}

/** The window a conversation (or, with `root`, one of its threads) has open, if any. */
export function chatWindow(state: ChatState, conv: string, root?: number): ChatWindow | undefined {
  return root ? state.threads[threadKey(conv, root)] : state.open[conv];
}

/** The conversation rows in sidebar order. */
export function chatConvs(state: ChatState): ChatConvDTO[] {
  return state.order.map((c) => state.convs[c]).filter((r): r is ChatConvDTO => r !== undefined);
}

/* A conversation's unread mark in the sidebar (c2, UC-60 and UC-61). Two states need the person and carry
   a count: `mention` (the mentions of them) and `direct` (a direct conversation's unread messages by
   someone else, as the daemon counts them: `unread_messages`). `unread` (a bold name) is any other unread
   message, `none` when it is read. A muted conversation shows only a mention. While the daemon is still
   catching up on a direct conversation (`behind`) its count is a minimum: with nothing counted yet it is
   `direct` with no number (count 0), since what is new there is still for the person. A direct conversation
   whose count is not known (an older daemon), or is a settled 0 with other unread activity such as an
   edit, is `unread` like any other. */
export interface ConvMark {
  state: "mention" | "direct" | "unread" | "none";
  count: number;
}

export function convMark(row: ChatConvDTO): ConvMark {
  const unread = row.unread ?? (row.head ?? 0) > (row.read_seq ?? 0);
  const mentions = row.mentions ?? 0;
  const direct = row.type === "dm" && unread && !row.muted ? row.unread_messages : undefined;
  if (direct != null && (direct > 0 || row.behind)) return { state: "direct", count: Math.max(direct, mentions) };
  if (mentions > 0) return { state: "mention", count: mentions };
  if (!unread || row.muted) return { state: "none", count: 0 };
  return { state: "unread", count: 0 };
}

/* Whether a chat-only Inbox row (a mention or direct message) has been read in chat,
   according to the conversation's read position (or the thread's, for a mention in a thread).
   A row without its own sequence (a sequence-less DM or a legacy thread mention missing thread_seq)
   is never marked read from an already-existing read position here, so a newly arriving row cannot
   be swallowed before the conversation cache catches up. */
export function chatMessageRead(
  item: { kind: string; chat?: { org?: string; conv: string; seq?: number | null; root?: number | null; thread_seq?: number | null; waiting?: boolean | null } | null },
  chat: Pick<ChatState, "org" | "convs" | "threadReads">,
): boolean {
  const c = item.chat;
  if (!c || c.waiting || c.org !== chat.org) return false;
  if (item.kind !== "chat_mention" && item.kind !== "chat_direct") return false;
  if (c.root) {
    if (!c.thread_seq) return false;
    return (chat.threadReads[threadKey(c.conv, c.root)] ?? 0) >= c.thread_seq;
  }
  const read = chat.convs[c.conv]?.read_seq ?? 0;
  return !!c.seq && read >= c.seq;
}

/* The company channel, then channels by name, then the rest (direct messages) in the daemon's order,
   newest first. */
function sidebarOrder(rows: ChatConvDTO[]): string[] {
  const channels = rows.filter((r) => r.type === "channel")
    .sort((a, b) => Number(!!b.company) - Number(!!a.company) || (a.name ?? "").localeCompare(b.name ?? "") || a.conv.localeCompare(b.conv));
  return [...channels, ...rows.filter((r) => r.type !== "channel")].map((r) => r.conv);
}

// -- the reducer -----------------------------------------------------------------------------------

const EMPTY: Omit<ChatWindow, "opened"> = {
  messages: [], pending: [], oldest: 0, newest: 0, more: false, loaded: false, stale: true, asked: 0, named: 0, watermark: 0, unconfirmed: false, held: [], gaps: [],
};

/* Every window marked stale, kept ones too, or only those of `conv`. `seq` (a conversation's sequence) is noted on
   the conversation's own window; a thread counts its replies by thread_seq, so a thread window is only
   marked stale, and its next read clears it. */
function markStale(state: ChatState, conv: string | null, seq: number): ChatState {
  const mark = (table: Record<string, ChatWindow>, keys: string[], named: number) => {
    if (!keys.some((k) => table[k])) return table;
    const out = { ...table };
    for (const k of keys) if (out[k]) out[k] = { ...out[k], stale: true, named: Math.max(out[k].named, named) };
    return out;
  };
  const threads = (table: Record<string, ChatWindow>) =>
    Object.keys(table).filter((k) => k.includes(":") && (conv === null || k.startsWith(`${conv}:`)));
  const own = (table: Record<string, ChatWindow>) =>
    conv === null ? Object.keys(table).filter((k) => !k.includes(":")) : [conv];
  return { ...state, open: mark(state.open, own(state.open), seq), threads: mark(state.threads, threads(state.threads), 0),
    kept: mark(mark(state.kept, own(state.kept), seq), threads(state.kept), 0) };
}

/* Reopen affected windows so the screen rereads the cache and drops in-flight pages; an affected kept one is
   dropped. A sweep affects every window. With previous rows, only an advancing floor and roots below it need
   replacement. */
function replaceWindows(state: ChatState, previous?: ChatState["convs"]): ChatState {
  let opened = state.opened;
  const affected = (key: string) => {
    if (!previous) return true;
    const [conv, root] = key.split(":");
    const floor = state.convs[conv].floor ?? 0;
    return floor > (previous[conv]?.floor ?? 0) && (root === undefined || Number(root) < floor);
  };
  const fresh = (table: Record<string, ChatWindow>) =>
    Object.fromEntries(Object.entries(table).map(([key, window]) =>
      [key, affected(key) ? { ...EMPTY, pending: window.pending, opened: ++opened } : window]));
  const open = fresh(state.open);
  const threads = fresh(state.threads);
  const dropped = Object.keys(state.kept).filter(affected);
  const forget = !previous && (Object.keys(state.directory).length > 0 || Object.keys(state.cards).length > 0);
  if (opened === state.opened && !dropped.length && !forget) return state;
  const kept = dropped.length ? Object.fromEntries(Object.entries(state.kept).filter(([k]) => !dropped.includes(k))) : state.kept;
  return { ...state, open, threads, kept, directory: forget ? {} : state.directory, cards: forget ? {} : state.cards, opened };
}

/* `table` less `conv`'s entry and those of its threads. */
function without<T>(table: Record<string, T>, conv: string): Record<string, T> {
  return Object.fromEntries(Object.entries(table).filter(([k]) => k !== conv && !k.startsWith(`${conv}:`)));
}

/* Everything read of `conv` dropped. */
function withoutConv(state: ChatState, conv: string): Pick<ChatState, "open" | "threads" | "kept" | "directory" | "cards" | "threadReads"> {
  return { open: without(state.open, conv), threads: without(state.threads, conv), kept: without(state.kept, conv),
    directory: without(state.directory, conv), cards: without(state.cards, conv), threadReads: without(state.threadReads, conv) };
}

/* The rows of `w` worth showing again at once: the newest, past any gap, which is where reopening lands. */
function toKeep(w: ChatWindow): ChatWindow {
  const gap = w.gaps[w.gaps.length - 1];
  const messages = (gap === undefined ? w.messages : w.messages.filter((m) => m.seq > gap)).slice(-KEPT_ROWS);
  return { ...w, messages, oldest: messages[0]?.seq ?? 0, more: w.more || messages.length < w.messages.length, held: [], gaps: [] };
}

/* The screens of these windows closed: each that was read moves to `kept`, the newest last. */
function closeWindows(state: ChatState, keys: string[]): ChatState {
  const open = { ...state.open };
  const threads = { ...state.threads };
  const kept = { ...state.kept };
  for (const key of keys) {
    const table = key.includes(":") ? threads : open;
    const w = table[key];
    if (!w) continue;
    delete table[key];
    delete kept[key];
    if (w.loaded) kept[key] = toKeep(w);
  }
  for (const key of Object.keys(kept).slice(0, -KEPT)) delete kept[key];
  return { ...state, open, threads, kept };
}

/* A card is kept only while a row of an open or kept window links its doc, however the row went (a close, the
   live tail, a floor) and also against an answer that lands after it did. */
function linkedCards(previous: ChatState, next: ChatState): ChatState {
  const { open, threads, kept, cards } = next;
  if (open === previous.open && threads === previous.threads && kept === previous.kept && cards === previous.cards) return next;
  const held = Object.keys(cards);
  if (!held.length) return next;
  const linked = new Set(Object.entries({ ...open, ...threads, ...kept }).flatMap(([key, w]) =>
    w.messages.flatMap((m) => (m.library ?? []).map((l) => `${key.split(":")[0]}:${l.doc}`))));
  return held.every((k) => linked.has(k)) ? next
    : { ...next, cards: Object.fromEntries(Object.entries(cards).filter(([k]) => linked.has(k))) };
}

/* A page the daemon answered, merged into its window: rows by seq (a changed row replaces its copy),
   the daemon's pending rows less any whose key a message now carries, and `more` from the read that
   reached the window's oldest row. A read of the foot holds the live tail (the rows not `held`) to its
   newest `keep` rows, so rows that arrive on their own never grow the window, or its rereads, without bound.
   Rows dropped above every row shown are `more`; rows dropped between rows shown open a gap there. An older
   page holds every row shown; a fill of a gap holds what it read, and closes the gap once it reaches the next
   row shown. A `replace` page starts the tail again from the log's newest rows, past the held rows. */
function merge(w: ChatWindow, { page, asked, root, changed, through, replace, fill, keep }: Extract<ChatAction, { type: "chat_page" }>,
  knownFloor = 0): ChatWindow {
  const shown = replace ? w.messages.filter((m) => isHeld(w, m.seq)) : w.messages;
  // A fill stops at the next row shown: rows past it belong to the gap after that row, if any, not this one.
  const next = fill === undefined ? undefined : w.messages.find((m) => m.seq > fill)?.seq;
  const rows = (page.messages ?? []).filter((m) => next === undefined || m.seq <= next);
  const bySeq = new Map(shown.map((m) => [m.seq, m]));
  for (const m of rows) bySeq.set(m.seq, m);
  // A thread's floor applies to its root, not the reply sequence.
  const floor = Math.max(knownFloor, page.floor ?? 0);
  let messages = [...bySeq.values()].filter((m) => (root ?? m.seq) >= floor).sort((a, b) => a.seq - b.seq);
  const carried = new Set(messages.map((m) => m.client_id).filter((k): k is string => !!k));
  const pending = (page.pending ?? []).filter((p) => !carried.has(p.client_id));
  const reachedOldest = shown.length === 0 || rows.some((m) => m.seq === messages[0]?.seq);
  let held = w.held;
  // Seqs after which rows are missing: the window's gaps, and wherever rows are dropped below.
  const missing = [...w.gaps];
  // A kept copy's rows are not missing when the page leaves them out: they are just not carried over.
  const dropped = replace && !w.restored ? w.messages.filter((m) => !isHeld(w, m.seq)).map((m) => m.seq) : [];
  if (fill !== undefined) {
    const last = rows[rows.length - 1]?.seq;
    const at = missing.indexOf(fill);
    if (at >= 0) missing.splice(at, 1);
    if (last !== undefined) {
      held = withHeld(held, fill + 1, last);
      if (next !== undefined && last < next) missing.push(last);
    }
  } else if (through === undefined && rows.length) {
    held = withHeld(held, messages[0].seq, w.newest || messages[messages.length - 1].seq);
  }
  if (replace) {
    // The rows between the held ones and the log's newest page were never read.
    const first = rows.find((m) => !isHeld(w, m.seq))?.seq;
    const below = first === undefined ? undefined : messages.filter((m) => m.seq < first).at(-1)?.seq;
    if (below !== undefined) missing.push(below);
  }
  if (through !== undefined && keep !== undefined) {
    const tail = messages.filter((m) => !isHeld({ held }, m.seq));
    if (tail.length > keep) {
      const drop = new Set(tail.slice(0, tail.length - keep).map((m) => m.seq));
      dropped.push(...drop);
      messages = messages.filter((m) => !drop.has(m.seq));
    }
  }
  // Each gap sits after the row shown before it; one with no row before it is rows above the window.
  const seqs = messages.map((m) => m.seq);
  const shownBefore = (seq: number) => {
    let lo = 0;
    let hi = seqs.length;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (seqs[mid] <= seq) lo = mid + 1;
      else hi = mid;
    }
    return lo ? seqs[lo - 1] : undefined;
  };
  const present = new Set(seqs);
  let above = false;
  const gapSet = new Set<number>();
  // A dropped row (that no page brought back) leaves a gap after the row shown before it.
  for (const seq of [...missing, ...dropped.filter((d) => !present.has(d)).map((d) => d - 1)]) {
    const g = shownBefore(seq);
    if (g === undefined) above = true;
    else if (g !== seqs[seqs.length - 1]) gapSet.add(g);
  }
  const gaps = [...gapSet].sort((a, b) => a - b);
  const oldest = messages[0]?.seq ?? 0;
  const newest = messages[messages.length - 1]?.seq ?? 0;
  const askedNow = Math.max(w.asked, asked);
  const more = above || (oldest > (root ? 0 : floor) && (reachedOldest ? !!page.more : w.more));
  // Only a read that reached the foot says how far the window is read; an older page says nothing of it.
  const watermark = through === undefined ? w.watermark : Math.max(w.watermark, through, newest);
  return { ...w, messages, pending, oldest, newest, more, loaded: true, watermark, held, gaps,
    // A daemon answering from its cache (`stale`) has confirmed nothing.
    restored: through === undefined || page.stale ? w.restored : false,
    head: through === undefined ? w.head : page.head ?? w.head,
    asked: askedNow, stale: !!changed || w.named > Math.max(askedNow, newest), unconfirmed: !!page.stale };
}

/* A refresh can show a refusal and the person can even discard it before the POST
   answers. Remember a change to this key only for the lifetime of this attempt.
   A resend may replace only the exact refusal the person acted on. */
export async function sendChatPending(store: AppStore, target: ChatPendingDTO, post: () => Promise<ChatPostResult>,
  fresh: () => boolean, mode: "insert" | "resend" = "insert"): Promise<void> {
  const { conv, root, client_id, operation } = target;
  const expected = mode === "resend" ? target : undefined;
  let superseded = false;
  const check = () => {
    if (superseded || !conv) return;
    const w = chatWindow(store.getState().chat, conv, root ?? undefined);
    superseded = w?.pending.find((p) => p.client_id === client_id) !== expected;
  };
  check();
  const unsubscribe = store.subscribe(check);
  try {
    const row = await post();
    if (superseded || !fresh() || row.state === "sent") return;
    store.dispatch({ type: "chat_pending", mode, pending: { ...target, ...row,
      conv: row.conv ?? conv, root: row.root ?? root ?? null,
      ...(operation === "request" ? { operation, text: target.text } : {}) } });
  } finally {
    unsubscribe();
  }
}

function withPending(w: ChatWindow, { pending, mode = "insert" }: Extract<ChatAction, { type: "chat_pending" }>): ChatWindow {
  const rest = w.pending.filter((p) => p.client_id !== pending.client_id);
  if (mode === "discard" || w.messages.some((m) => m.client_id === pending.client_id)) {
    return rest.length === w.pending.length ? w : { ...w, pending: rest };
  }
  // A refresh can report a refusal before the initial POST returns its waiting row.
  if (mode === "insert" && rest.length !== w.pending.length) return w;
  return { ...w, pending: [...rest, pending] };
}

/* The key an unsent draft is kept under: the account (organization and person) first, so a second person
   signing in on this machine never finds, or sends, the first one's text in a shared conversation. */
export const chatDraftKey = (chat: Pick<ChatState, "org" | "me">, conv: string, root?: number): string =>
  `chat:${encodeURIComponent(chat.org ?? "")}:${encodeURIComponent(chat.me?.sub ?? "")}:${conv}${root === undefined ? "" : `:${root}`}`;

// Clearing a confirmed loss starts a new membership. A request made before the loss
// must stay stale even if the person has already rejoined when its answer arrives.
function rejoined(previous: ReadonlyMap<string, number>, lost: Set<string>, conv: string) {
  if (!lost.delete(conv)) return previous;
  return new Map(previous).set(conv, (previous.get(conv) ?? 0) + 1);
}

function keepNewerRead(row: ChatConvDTO, previous: ChatConvDTO | undefined): ChatConvDTO {
  const read = previous?.read_seq ?? 0;
  if (!previous || (row.read_seq ?? 0) > read) return row;
  const head = row.head ?? 0;
  const previousHead = previous.head ?? 0;
  if ((row.read_seq ?? 0) === read && head >= previousHead) return row;
  if (head <= previousHead) return { ...row, head: previousHead, read_seq: read, mentions: previous.mentions,
    unread: previous.unread ?? previousHead > read, unread_messages: previous.unread_messages };
  return { ...row, read_seq: read, mentions: previous.mentions,
    unread: head > read && row.unread !== false, unread_messages: head <= read ? 0 : undefined };
}

export function reduceChat(state: ChatState, action: ChatAction | { type: string }): ChatState {
  const next = reduceAction(state, action);
  return next === state ? state : linkedCards(state, next);
}

function reduceAction(state: ChatState, action: ChatAction | { type: string }): ChatState {
  if (action.type === "stream") return applyStream(state, (action as { type: "stream"; message: StreamMessage }).message);
  if (!isChatAction(action)) return state;
  switch (action.type) {
    case "chat_state": {
      const s = action.state;
      const org = s.org ?? null;
      // Signed out, chat turned off, another organization or another person (a direct switch, with no
      // sign-out between): nothing read before is this one's.
      const sub = s.me?.sub ?? null;
      // A known person who is gone from the state (the daemon's connecting answer between two people, same
      // organization, no `me`) counts too: a request begun as them must not still read as current when the
      // next person arrives, as nothing would then show that the account had changed.
      const reset = (state.on && !s.on) || (state.org !== null && org !== state.org)
        || (state.me?.sub != null && sub !== state.me.sub);
      const rows = s.on ? (s.conversations ?? (reset ? [] : Object.values(state.convs))).filter((r) => !r.ended_at)
        .map((row) => keepNewerRead(row, reset ? undefined : state.convs[row.conv])) : [];
      const convs = Object.fromEntries(rows.map((r) => [r.conv, r]));
      // Only a complete list can establish that a previously joined conversation disappeared.
      const lost = new Set(!reset && org ? state.removed.get(org) : undefined);
      let rejoins = reset ? initialChat.rejoins : state.rejoins;
      if (!reset && s.conversations) {
        for (const id of state.order) if (!Object.hasOwn(convs, id)) lost.add(id);
      }
      for (const row of s.conversations ?? []) {
        if (row.ended_at) lost.add(row.conv);
        else rejoins = rejoined(rejoins, lost, row.conv);
      }
      // A connecting response may still have no org. Once known, keep only its losses.
      const removed = org ? new Map([[org, lost]]) : reset ? initialChat.removed : state.removed;
      const keep = <T,>(table: Record<string, T>) => reset ? {}
        : Object.fromEntries(Object.entries(table).filter(([k]) => convs[k.split(":")[0]] !== undefined));
      return replaceWindows({ ...state, stateRead: "ready", on: s.on, whyOff: s.on ? null : s.why_off ?? null, wasOn: !s.on && !!s.was_on, link: s.link ?? "offline", org,
        me: s.me ?? null, settings: s.settings ?? null, features: s.features ?? [], convs, removed, rejoins, order: sidebarOrder(rows),
        open: keep(state.open), threads: keep(state.threads), kept: keep(state.kept), directory: keep(state.directory),
        cards: keep(state.cards),
        threadReads: keep(state.threadReads), here: reset ? initialChat.here : state.here,
        gen: state.gen + Number(reset) }, state.convs);
    }
    case "chat_state_failed":
      return state.stateRead === "failed" ? state : { ...state, stateRead: "failed" };
    case "chat_conv": {
      const removed = new Map(state.removed);
      const lost = new Set(state.org ? removed.get(state.org) : undefined);
      if (state.org) removed.set(state.org, lost);
      if (action.row === null || action.row.ended_at) {
        lost.add(action.conv);
        const convs = { ...state.convs };
        delete convs[action.conv];
        return { ...state, convs, removed, order: state.order.filter((c) => c !== action.conv), ...withoutConv(state, action.conv) };
      }
      const rejoins = rejoined(state.rejoins, lost, action.conv);
      const convs = { ...state.convs, [action.conv]: keepNewerRead(action.row, state.convs[action.conv]) };
      return replaceWindows({ ...state, convs, removed, rejoins, order: sidebarOrder(Object.values(convs)) }, state.convs);
    }
    case "chat_open": {
      if (!state.convs[action.conv] || chatWindow(state, action.conv, action.root)) return state;
      const key = action.root ? threadKey(action.conv, action.root) : action.conv;
      const { [key]: before, ...kept } = state.kept;
      const opened = state.opened + 1;
      const w: ChatWindow = before ? { ...before, opened, stale: true, restored: true } : { ...EMPTY, opened };
      return action.root
        ? { ...state, opened, kept, threads: { ...state.threads, [key]: w } }
        : { ...state, opened, kept, open: { ...state.open, [key]: w } };
    }
    case "chat_page": {
      // Asked before a sign-out or switch, for a conversation since left, or for a window since closed
      // (another thread opened) or closed and opened again: not this window's answer.
      if (action.gen !== state.gen || !state.convs[action.conv]) return state;
      const w = chatWindow(state, action.conv, action.root);
      if (!w || w.opened !== action.opened) return state;
      const next = merge(w, action, state.convs[action.conv].floor);
      return action.root
        ? { ...state, threads: { ...state.threads, [threadKey(action.conv, action.root)]: next } }
        : { ...state, open: { ...state.open, [action.conv]: next } };
    }
    case "chat_reaction": {
      const { conv, root, opened, base, emoji, sub, on } = action;
      const w = chatWindow(state, conv, root);
      const row = w?.messages.find((m) => m.seq === base.seq);
      if (!w || w.opened !== opened || !row || row.deleted) return state;
      // A page can arrive during the write. Preserve its edits and other people's reactions, and read again:
      // it may be from before the write, or hold a later change by this person's other device.
      const reactions = row === base ? action.reactions : withOwnReaction(row.reactions ?? [], emoji, sub, on);
      const next = { ...w, stale: w.stale || row !== base, messages: w.messages.map((m) => m === row ? { ...m, reactions } : m) };
      return root
        ? { ...state, threads: { ...state.threads, [threadKey(conv, root)]: next } }
        : { ...state, open: { ...state.open, [conv]: next } };
    }
    case "chat_hold": {
      const w = chatWindow(state, action.conv, action.root);
      if (!w || w.opened !== action.opened || isHeld(w, action.seq) || !w.messages.some((m) => m.seq === action.seq)) return state;
      const next = { ...w, held: withHeld(w.held, action.seq, action.seq) };
      return action.root
        ? { ...state, threads: { ...state.threads, [threadKey(action.conv, action.root)]: next } }
        : { ...state, open: { ...state.open, [action.conv]: next } };
    }
    case "chat_close": {
      if (action.root) {
        const key = threadKey(action.conv, action.root);
        return state.threads[key] ? closeWindows(state, [key]) : state;
      }
      if (!state.open[action.conv]) return state;
      return closeWindows(state, [...Object.keys(state.threads).filter((k) => k.startsWith(`${action.conv}:`)), action.conv]);
    }
    case "chat_directory": {
      const { conv, gen, swept, membership, rows, memberCount, memberKey } = action;
      if (gen !== state.gen || swept !== state.swept || !state.convs[conv] || state.rejoins.get(conv) !== membership) return state;
      const previous = state.directory[conv]?.rows;
      const people = new Set([...(previous?.keys() ?? []), ...rows.keys()]);
      const photosChanged = [...people].some((sub) => (previous?.get(sub)?.photo ?? null) !== (rows.get(sub)?.photo ?? null));
      return { ...state, directory: { ...state.directory, [conv]: { rows, memberCount, memberKey } },
        avatarRevision: state.avatarRevision + (photosChanged ? 1 : 0) };
    }
    case "chat_card": {
      const { conv, doc, gen, swept, membership, card } = action;
      if (gen !== state.gen || swept !== state.swept || !state.convs[conv] || state.rejoins.get(conv) !== membership) return state;
      const key = `${conv}:${doc}`;
      const cards = card?.link.access === false || !card
        ? Object.fromEntries(Object.entries(state.cards).filter(([k]) => !k.endsWith(`:${doc}`)))
        : { ...state.cards };
      if (card) cards[key] = card;
      return { ...state, cards };
    }
    case "chat_pending": {
      const p = action.pending;
      if (!p.conv) return state;
      const w = chatWindow(state, p.conv, p.root ?? undefined);
      if (!w) return state;
      const next = withPending(w, action);
      if (next === w) return state;
      return p.root
        ? { ...state, threads: { ...state.threads, [threadKey(p.conv, p.root)]: next } }
        : { ...state, open: { ...state.open, [p.conv]: next } };
    }
    case "chat_read": {
      if (action.root) {
        const key = threadKey(action.conv, action.root);
        const prev = state.threadReads[key] ?? 0;
        if (!state.convs[action.conv] || action.read_seq <= prev) return state;
        return { ...state, threadReads: { ...state.threadReads, [key]: action.read_seq } };
      }
      const row = state.convs[action.conv];
      if (!row || action.read_seq <= (row.read_seq ?? 0)) return state;
      const head = Math.max(row.head ?? 0, action.head ?? 0);
      // The answer saw every event this row has. If the row has moved on since (a refresh came in first), a
      // newer head wins.
      const covers = (action.head ?? 0) >= head && !(action.behind && !row.behind);
      // Read to the head, nothing is left to count; short of it, what the daemon counted past the new marker.
      // A count from before the row's newest events says nothing of them: it is dropped, and the rows are
      // read again for the daemon's own.
      const stale = action.read_seq < head && !covers && row.unread_messages != null;
      const convs = { ...state.convs, [action.conv]: { ...row, read_seq: action.read_seq, mentions: action.mentions,
        // The daemon knows which events in the tail should contribute an unread mark.
        unread: head > action.read_seq && !(action.unread === false && covers),
        unread_messages: action.read_seq >= head ? 0 : covers ? action.unread_messages : undefined } };
      return { ...state, convs, reread: stale ? state.reread + 1 : state.reread };
    }
    case "chat_me":
      return { ...state, me: action.me };
  }
}

/* The bus: a chat.changed for a conversation with a window marks it stale (the screen then reads
   what is past its newest row). Lost events may hide a retention sweep, so reopen every window. Either asks
   for the conversation rows again (`reread`), except an outbox row's change, which no row shows. */
function applyStream(state: ChatState, m: StreamMessage): ChatState {
  if (m.type === "resnapshot") {
    if (m.reason === "reads_free") return state;
    const refreshed = m.reason === "events_lost" ? replaceWindows(state) : markStale(state, null, 0);
    return { ...refreshed, reread: state.reread + 1, swept: state.swept + 1, avatarRevision: state.avatarRevision + 1 };
  }
  if (m.type !== "event") return state;
  const e = chatChanged(m);
  if (!e || (state.org !== null && e.org !== state.org)) return state;
  // A bootstrap ahead of the cache couldn't yet tell whether the unseen events counted as unread.
  if (e.what === "plan" && e.conv && state.convs[e.conv] && !state.convs[e.conv].behind) return state;
  if (e.what === "here") {
    if (!state.org || !e.conv || e.seq === undefined || e.at === undefined) return state;
    return { ...state, here: [...state.here, { conv: e.conv, seq: e.seq, root: e.root, reply: e.reply, at: e.at }].slice(-50) };
  }
  if (e.what === "pending" && e.conv === "library") return { ...state, libraryDelivery: state.libraryDelivery + 1 };
  const reread = e.what === "pending" ? { ...state, delivery: state.delivery + 1 } : { ...state, reread: state.reread + 1 };
  if (e.what === "state") return { ...reread, avatarRevision: state.avatarRevision + 1 };
  if (e.what === "conv" && e.removed && e.conv && e.org) {
    if (state.org === null) {
      const removed = new Map(state.removed);
      removed.set(e.org, new Set(removed.get(e.org)).add(e.conv));
      return { ...reread, removed };
    }
    return reduceChat(reread, { type: "chat_conv", conv: e.conv, row: null });
  }
  // A `message` with no conversation is the offline retention sweep: it deleted rows from any conversation and
  // moved no floor, so a window cannot learn which of its rows went by reading past its newest one.
  if (!e.conv && e.what === "message") return { ...replaceWindows(reread), swept: state.swept + 1 };
  // Message invalidations include changes to existing rows, such as edits and reactions.
  if (!e.conv || (e.what !== "message" && e.what !== "pending")) return reread;
  return markStale(reread, e.conv, e.what === "message" && !e.root ? e.seq ?? 0 : 0);
}
