/* The app's one store: a pure reducer over daemon snapshots and stream
   messages, and a minimal subscribe / dispatch container for it.

   Snapshots are authoritative (plan 2.4): the store takes the snapshot and
   inbox whole on connect, and an event it can patch in place (an agent's
   status, a removed workspace, a git sweep, liveness, org status) it patches.
   Any other event marks the store stale, and sync.ts fetches a fresh snapshot. */

import type { InboxItemDTO, WorkspaceDTO } from "../api/schema";
import type { AccountInfo } from "../api/client";
import type { AppUpdateStatus } from "../api/tauri";
import type { BusEvent, OrgNotice, StreamMessage, StreamState } from "../api/events";
import { busyLane } from "../api/errors";
import { itemDecision, itemKey } from "../screens/Inbox/items";
import { isPastWorker } from "./overview";
import { type ChatAction, type ChatState, chatMessageRead, initialChat, reduceChat } from "./chat";
import { chatAccountFresh, verifiedChatAccount } from "./chatAccount";

export const RECENT_EVENTS = 50;

type AgentStatusPatch = { event: number; began: number; status: string; status_since: number; deciding: boolean };

export interface PendingInboxEditor {
  item: InboxItemDTO;
  owner: string | null;
  before: string[];
  after: string[];
}

type InboxActionState =
  | { decision: string; phase: "pending"; hide: boolean; editor?: PendingInboxEditor }
  /* `created`: the time of the comment replied to. A newer one on the same thread shows, even in the same words. */
  | { decision: string; phase: "settled"; after: number; until: "snapshot" | "removed"; created?: number | null };

interface InboxDraftNotice {
  owner: string | null;
  text: string;
  draft: string;
}

export interface AppState {
  connection: StreamState | "idle";
  /* Changes monotonically even when a reconnect returns to the same state. */
  connectionGeneration: number;
  /* How many times the events connection has opened: a new value is a new socket, which only hears
     of what the daemon does from then on (closing and reconnecting leave it as it is). */
  connectionOpens: number;
  /* The connection that last reported an unreplayable gap. */
  eventLossGeneration: number | null;
  /* The cursor at the last replay gap. Replaced for every gap, even on one connection. */
  eventGap: { cursor: number } | null;
  /* Per read lane ("one", "render", "list"), how many times the daemon has said it is free again
     (its "reads_free" resnapshots): a read it answered busy reads again when its lane's count moves
     (BusyReads). */
  readsFree: Record<string, number>;
  /* Invalidates pending reads after a close or rewind. */
  lifecycleVersion: number;
  /* Shared identity and the ticket of the newest account read applied. */
  account: AccountInfo | null;
  accountBegan: number;
  /* Last confirmed IDs survive partial account reads. Only account resets fence GET /chat. */
  chatAccount: { sub?: string; org?: string; generation: number };
  /* The newest bus event id applied: what a reconnect resumes from. */
  lastEventId: number;
  /* The last event that may change the Library's list of local plans. */
  libraryPlanEvent: number;
  /* A plan event without a document ID requires every mounted record to be read again. */
  libraryUnscopedEvent: number;
  /* Per-document invalidation for mounted chat cards. */
  libraryDocChanges: ReadonlyMap<string, number>;
  workspaces: WorkspaceDTO[];
  inbox: InboxItemDTO[];
  /* Inbox decisions in flight or acknowledged since the last relevant read. */
  inboxActions: ReadonlyMap<string, InboxActionState>;
  inboxDraftNotices: Record<string, InboxDraftNotice>;
  /* Past ids also suppress independently fetched permission groups. A live
     snapshot of the same id clears it when a session is continued. */
  pastWorkers: string[];
  /* Agent id → whether its process is alive, from the daemon's liveness sweep. */
  alive: Record<string, boolean>;
  /* How many liveness messages have come, and agent id → the one that last said its `alive`: a check
     of that word (store/panes.ts recovered) answers for that one, not for one said after it. */
  liveness: number;
  aliveAt: Record<string, number>;
  org: { bar: string[] | null; notices: OrgNotice[] };
  /* Something changed that only a fresh snapshot shows. */
  stale: boolean;
  /* A snapshot has arrived: the inbox is the daemon's, not the empty start. */
  synced: boolean;
  /* The Inbox can sync before an account is known. Even an empty owned read seeds chat notifications. */
  chatInboxSynced: boolean;
  /* Advances only when a successful snapshot is applied, not when a refresh settles. */
  snapshotVersion: number;
  /* When the read whose rows are applied began (snapshotTicket): a read begun before it,
     ending later (the panes gate's, overtaken by sync's), never puts older rows over them. */
  snapshotBegan: number;
  /* Status events newer than the last snapshot's cursor, by agent. */
  agentStatuses: ReadonlyMap<string, AgentStatusPatch>;
  /* Session root → its chat's own row (GET /sessions/{root}/view), read once it was back after a restart, and
     the ticket of that moment: a whole snapshot begun before it (seconds each while sessions come back) can
     still land with the chat as the last daemon left it, so the row is kept over such a snapshot's rows
     until one begun after it is applied. */
  sessionViews: Record<string, { began: number; workspace: WorkspaceDTO }>;
  /* Agent id → the pane its launch announced (agent.pane_registered) and that event's id: a new session's
     pane shows from the event, not from a whole snapshot rendered after it (seconds each on a busy machine),
     and a snapshot whose reads began before the event keeps it. Gone once a later read is applied. `row`:
     the agent's workspace as the snapshot lists it, the agent alone in it, for rows that don't list it yet
     (a session just started: its tree, hence its pane, would wait for a snapshot that does). */
  panes: Record<string, { event: number; window: string; tmux_server: string | null; row: WorkspaceDTO | null }>;
  /* Visual id → the bus event that took it out of the Inbox (read, answered, dismissed), and up to which
     revision: an inbox read begun before that event still has it, and mustn't put it back. Gone once a
     later read is applied. */
  settledVisuals: Record<string, { event: number; rev: number }>;
  /* Confirmed message deletions for this chat account, including replies never opened here. */
  deletedMessages: ReadonlySet<string>;
  /* The newest bus events, oldest first (for notifications). */
  recent: BusEvent[];
  error: string | null;
  /* The app's own updates, as the shell last announced them (appUpdates.ts); null without a shell. */
  appUpdate: AppUpdateStatus | null;
  /* Team chat (store/chat.ts): every action passes through its reducer. */
  chat: ChatState;
}

export type Action =
  | { type: "account"; account: AccountInfo; began?: number }
  | { type: "app_update"; status: AppUpdateStatus }
  | { type: "inbox_action"; key: string; entry: InboxActionState | null }
  | { type: "inbox_draft_notice"; key: string; notice: InboxDraftNotice | null }
  | { type: "connection"; state: StreamState }
  /* `since`: the newest bus event applied when the reads began (sync.ts); the store's own when absent. */
  | { type: "snapshot"; workspaces: WorkspaceDTO[]; inbox?: InboxItemDTO[]; began?: number; since?: number;
      chatOwner?: { gen: number; org: string; sub: string } | null; inboxGen?: number; relatedAccount?: string }
  /* A session's chat alone (sessionViews), `began`: the ticket taken when it was known to be back. */
  | { type: "session_view"; root: string; workspace: WorkspaceDTO; began: number }
  | { type: "stream"; message: StreamMessage }
  /* The engine confirmed a visual read up to `rev`, and it asks nothing more: its card goes now, ahead of the bus. */
  | { type: "visual_read"; id: string; rev: number }
  | { type: "error"; message: string }
  | ChatAction;

export const initialState: AppState = {
  connection: "idle",
  connectionGeneration: 0,
  connectionOpens: 0,
  eventLossGeneration: null,
  eventGap: null,
  readsFree: {},
  lifecycleVersion: 0,
  account: null,
  accountBegan: 0,
  chatAccount: { generation: 0 },
  lastEventId: 0,
  libraryPlanEvent: 0,
  libraryUnscopedEvent: 0,
  libraryDocChanges: new Map(),
  workspaces: [],
  inbox: [],
  inboxActions: new Map(),
  inboxDraftNotices: {},
  pastWorkers: [],
  alive: {},
  liveness: 0,
  aliveAt: {},
  org: { bar: null, notices: [] },
  stale: false,
  synced: false,
  chatInboxSynced: false,
  snapshotVersion: 0,
  snapshotBegan: 0,
  agentStatuses: new Map(),
  sessionViews: {},
  panes: {},
  settledVisuals: {},
  deletedMessages: new Set(),
  recent: [],
  error: null,
  appUpdate: null,
  chat: initialChat,
};

let tickets = 0;
let accountReads = 0;

export function accountTicket(): number {
  return ++accountReads;
}

/* Orders snapshot and recovery reads with status events in this app. */
export function snapshotTicket(): number {
  return ++tickets;
}

// service.inbox scopes notices, reviews, plan approvals and the team feed to
// the account. Group alone can't distinguish these from local permission blocks.
const accountKinds = new Set([
  "org_notice", "review_requested", "signed_off", "changes_requested", "plan_approved", "waiting_approval",
  "sent_work_request", "team_waits_unavailable",
  "shared_doc_comment", "signoff_progress", "shared_with_you", "access_requested",
  "plan_taken", "plan_released", "plan_assigned", "plan_moved", "plan_admin_released", "plan_as_built", "plan_updated",
  "part_ready", "part_moved",
]);

function localInboxItem(item: InboxItemDTO): boolean {
  return !item.chat && !accountKinds.has(item.kind);
}

export function inboxRelatedAccount({ account, chat, chatAccount }: AppState): string {
  return JSON.stringify([chatAccount.generation, chat.gen, chat.me?.sub ?? chatAccount.sub ?? account?.email,
    chat.org ?? chatAccount.org]);
}

function clearQuestionLinks(item: InboxItemDTO): InboxItemDTO {
  return item.kind === "question" && item.related != null ? { ...item, related: undefined } : item;
}

// Work requests and permission prompts have their own access rules. Message excerpts
// stay hidden after access is lost even when the daemon serves its last good feed.
function visibleInChat(item: InboxItemDTO, chat: ChatState, deleted: ReadonlySet<string>): boolean {
  if (!item.chat) return true;
  const { org, conv } = item.chat;
  if (org !== chat.org) return false;
  // `chat_unsent` is listed because its conversation is gone.
  if (item.kind === "chat_work_request" || item.kind === "permission" || item.kind === "chat_unsent") return true;
  if (deleted.has(JSON.stringify([org, conv, item.chat.root ?? 0, item.chat.seq]))) return false;
  // A reset clears removal history. The daemon supplies the full list with the verified account.
  return !chat.removed.get(org)?.has(conv) && (!verifiedChatAccount(chat) || Object.hasOwn(chat.convs, conv));
}

function applyChatRead(inbox: InboxItemDTO[], chat: ChatState): InboxItemDTO[] {
  let changed = false;
  const next = inbox.map((item) => {
    if (item.read === true || !chatMessageRead(item, chat)) return item;
    changed = true;
    return { ...item, read: true };
  });
  return changed ? next : inbox;
}

export function reduce(state: AppState, action: Action): AppState {
  let next = reduceApp(state, action);
  const chat = reduceChat(next.chat, action);
  // Local questions survive an account switch, but their suggestions were read for the old account.
  if ((chat !== state.chat || next.account !== state.account) &&
      inboxRelatedAccount(state) !== inboxRelatedAccount({ ...next, chat })) {
    next = { ...next, inbox: next.inbox.map(clearQuestionLinks) };
  }
  // Connecting chat has no subject to compare, so verification can reveal a
  // different owner without bumping gen. Only keep a known matching feed.
  const verified = chat !== state.chat && !verifiedChatAccount(state.chat) && verifiedChatAccount(chat);
  const changedOwner = verified && (verified.sub !== state.chatAccount.sub || verified.org !== state.chatAccount.org);
  // Either reducer can change the account. Compare once against the state before dispatch.
  // The daemon also reports signed_out while the chat link is absent,
  // even when the app has confirmed a signed-in Library account.
  if (chat.gen !== state.chat.gen || changedOwner
    || (!next.account?.signed_in && chat.whyOff === "signed_out" && state.chat.whyOff !== "signed_out")) {
    return { ...next, chat, agentStatuses: new Map(), chatInboxSynced: false,
      deletedMessages: new Set(), inbox: next.inbox.filter(localInboxItem) };
  }
  if (chat.removed !== state.chat.removed || next.deletedMessages !== state.deletedMessages) {
    const inbox = next.inbox.filter((item) => visibleInChat(item, chat, next.deletedMessages));
    if (inbox.length !== next.inbox.length) next = { ...next, inbox };
  }
  if (next.inbox !== state.inbox || chat.convs !== state.chat.convs || chat.threadReads !== state.chat.threadReads) {
    const inbox = applyChatRead(next.inbox, chat);
    if (inbox !== next.inbox) next = { ...next, inbox };
  }
  return chat === next.chat ? next : { ...next, chat };
}

function accountOrg(account: AccountInfo | null) {
  return account?.org_id || account?.orgs?.find((org) => org.current)?.id;
}

export function memberOrgId(account: AccountInfo | null) {
  if (!account?.signed_in) return;
  const id = accountOrg(account);
  if (id && !account.orgs?.some(org => org.id === id && org.personal)) return id;
}

function chatForAccount({ chat, account, chatAccount }: AppState, next: AccountInfo): Pick<AppState, "chat" | "chatAccount"> {
  // Chat can verify the person before the account read, or keep that identity through
  // an incomplete account read. Only two known, different IDs establish a switch.
  const sub = chat.me?.sub || chatAccount.sub;
  const org = chat.org || chatAccount.org;
  const nextOrg = accountOrg(next);
  const signedOut = next.signed_in === false;
  const reset = signedOut ? account?.signed_in !== false || chat.on
    : (sub && next.subject && sub !== next.subject) || (org && nextOrg && org !== nextOrg);
  const generation = chatAccount.generation + (reset ? 1 : 0);
  if (reset) {
    chat = { ...initialChat, gen: chat.gen + 1, opened: chat.opened, reread: chat.reread + 1,
      whyOff: signedOut ? "signed_out" : null };
  } else if (account?.signed_in === false && next.signed_in) {
    chat = { ...chat, reread: chat.reread + 1 };
  }
  return { chat, chatAccount: signedOut ? { generation }
    : { generation, sub: next.subject || sub, org: nextOrg || org } };
}

/* Whether settling a visual up to `rev` clears this card. A newer revision's still waits, and a card
   that names none is another task about the same visual (a plan's comparison). */
const clears = (item: InboxItemDTO, id: string, rev: number) => item.visual_id === id && item.visual_rev != null && item.visual_rev <= rev;

function reduceApp(state: AppState, action: Action): AppState {
  switch (action.type) {
    case "account":
      if (action.began !== undefined && action.began < state.accountBegan) return state;
      return { ...state, account: action.account, accountBegan: action.began ?? state.accountBegan,
        agentStatuses: state.account?.signed_in === false && action.account.signed_in ? new Map() : state.agentStatuses,
        ...chatForAccount(state, action.account) };
    case "app_update":
      return { ...state, appUpdate: action.status };
    case "inbox_action": {
      const inboxActions = new Map(state.inboxActions);
      if (action.entry) inboxActions.set(action.key, action.entry);
      else inboxActions.delete(action.key);
      return { ...state, inboxActions };
    }
    case "inbox_draft_notice": {
      const inboxDraftNotices = { ...state.inboxDraftNotices };
      if (action.notice) inboxDraftNotices[action.key] = action.notice;
      else delete inboxDraftNotices[action.key];
      return { ...state, inboxDraftNotices };
    }
    case "connection": {
      const opened = action.state === "open" && state.connection !== "open";
      return { ...state, connection: action.state,
        agentStatuses: opened && state.connectionOpens > 0 ? new Map() : state.agentStatuses,
        connectionGeneration: state.connectionGeneration + Number(state.connection !== action.state),
        connectionOpens: state.connectionOpens + Number(opened) };
    }
    case "snapshot": {
      if (action.began !== undefined && action.began < state.snapshotBegan) return state;
      // The pane gate can apply ready rows before inbox answers. Keep the
      // inbox's contents and initial-sync status until that read arrives.
      let { inbox = state.inbox } = action;
      let { chatInboxSynced } = state;
      let settledVisuals = state.settledVisuals;
      if (action.inbox !== undefined) {
        // A visual settled after these reads began stays out; one settled before is the engine's to say.
        const since = action.since ?? state.lastEventId;
        // Sync sends null for a read begun without an identity. Only locally supplied
        // snapshots omit the owner. An unowned read still updates the rest of the Inbox.
        const owner = action.chatOwner;
        const { chat } = state;
        const currentChat = owner === undefined || (owner !== null && chatAccountFresh(chat, owner));
        if (currentChat) chatInboxSynced = true;
        // Library and org activity also work with chat disabled. An unowned
        // read must still be in the same generation and still unowned.
        const currentAccount = currentChat || (owner === null
          && action.inboxGen === chat.gen && !verifiedChatAccount(chat)
          && (state.account?.signed_in || chat.whyOff !== "signed_out"));
        inbox = inbox.filter((i) => {
          const settled = i.visual_id ? state.settledVisuals[i.visual_id] : undefined;
          if (settled && settled.event > since && clears(i, i.visual_id!, settled.rev)) return false;
          // The person's own unsent words are theirs with chat off too; no excerpt of anyone else's is.
          if (i.chat) return (currentChat || (i.kind === "chat_unsent" && currentAccount)) && visibleInChat(i, chat, state.deletedMessages);
          return currentAccount || localInboxItem(i);
        });
        if (action.relatedAccount !== undefined && action.relatedAccount !== inboxRelatedAccount(state)) {
          inbox = inbox.map(clearQuestionLinks);
        }
        settledVisuals = Object.fromEntries(Object.entries(state.settledVisuals).filter(([, s]) => s.event > since));
      }
      // A chat read alone after this read began is newer than its row here (sessionViews).
      const sessionViews = Object.fromEntries(Object.entries(state.sessionViews)
        .filter(([, v]) => action.began !== undefined && v.began > action.began));
      // A pane announced after these reads began is newer than their rows (panes).
      const announcedSince = action.since ?? state.lastEventId;
      const panes = Object.fromEntries(Object.entries(state.panes).filter(([, p]) => p.event > announcedSince));
      const workspaces = withPanes(
        Object.values(sessionViews).reduce((rows, v) => withChat(rows, v.workspace), action.workspaces), panes);
      // Sync supplies the bus cursor. Use local tickets for recovery reads
      // and for fresh status events numbered below the previous daemon's cursor.
      const { since, began } = action;
      const gapCursor = state.eventGap?.cursor;
      const agentStatuses = new Map([...state.agentStatuses].filter(([, status]) =>
        since !== undefined && (gapCursor === undefined || status.event > gapCursor)
          ? status.event > since : began !== undefined && status.began > began));
      const patches = new Map([...agentStatuses].filter(([id, status]) => status.began > (sessionViews[id]?.began ?? 0)));
      const live = liveSnapshot(withAgentStatuses(workspaces, patches), inbox, state.pastWorkers);
      return { ...state, ...live, stale: false,
        synced: state.synced || action.inbox !== undefined, chatInboxSynced, error: null,
        snapshotVersion: state.snapshotVersion + 1, snapshotBegan: Math.max(state.snapshotBegan, action.began ?? 0),
        inboxActions: action.inbox === undefined ? state.inboxActions : reconcileInboxActions(state.inboxActions, live.inbox, action.began),
        settledVisuals, sessionViews, panes, agentStatuses };
    }
    case "visual_read":
      return { ...state, inbox: state.inbox.filter((i) => !clears(i, action.id, action.rev)) };
    case "session_view": {
      // A whole snapshot begun after the session was back has it already, with the rest.
      if (state.snapshotBegan > action.began) return state;
      const statuses = new Map([...state.agentStatuses].filter(([, status]) => status.began > action.began));
      const [workspace] = withAgentStatuses([action.workspace], statuses);
      return { ...state, workspaces: withChat(state.workspaces, workspace),
        sessionViews: { ...state.sessionViews, [action.root]: { began: action.began, workspace: action.workspace } } };
    }
    case "error":
      return { ...state, error: action.message };
    case "stream": {
      const message = action.message;
      const ended = message.type === "event" && (message.kind === "agent.closed"
        || (message.kind === "agent.status" && message.payload.status === "rewound"));
      return applyMessage(ended ? { ...state, lifecycleVersion: state.lifecycleVersion + 1 } : state, message);
    }
    default:
      return state;     // a chat action: reduceChat's
  }
}

function reconcileInboxActions(actions: AppState["inboxActions"], inbox: InboxItemDTO[], began?: number): AppState["inboxActions"] {
  if (actions.size === 0) return actions;
  // A read begun before acknowledgment can still carry the original item.
  // A current read can also confirm a dismissal or removal.
  const next = new Map([...actions].filter(([key, entry]) =>
    entry.phase === "pending" || (began !== undefined && began <= entry.after) ||
    (entry.until !== "snapshot" && inbox.some((item) => itemKey(item) === key && hidesInboxItem(entry, item))),
  ));
  return next.size === actions.size ? actions : next;
}

export function inboxActionHidden(actions: AppState["inboxActions"], item: InboxItemDTO): boolean {
  const entry = actions.get(itemKey(item));
  return entry !== undefined && hidesInboxItem(entry, item);
}

function hidesInboxItem(entry: InboxActionState, item: InboxItemDTO): boolean {
  return entry.decision === itemDecision(item) &&
    (entry.phase === "pending" ? entry.hide : entry.created == null || entry.created === item.created_at);
}

/* `rows` with a chat read alone (`row`: its workspace with that agent only) in its place: its agent put
   over the one listed, or added (a root the last snapshot left out, stopped), the rest of the workspace as
   listed; its whole row when the workspace isn't listed. */
function withChat(rows: WorkspaceDTO[], row: WorkspaceDTO): WorkspaceDTO[] {
  const chat = row.agents?.[0];
  if (!chat) return rows;
  if (!rows.some((w) => w.id === row.id)) return [...rows, row];
  return rows.map((w) => {
    if (w.id !== row.id) return w;
    const agents = w.agents ?? [];
    return { ...w, agents: agents.some((a) => a.id === chat.id) ? agents.map((a) => (a.id === chat.id ? chat : a)) : [...agents, chat] };
  });
}

/* `rows` with each announced pane (AppState.panes) on its agent: where the agent is listed, on its entry;
   where it isn't, its event's row put in (the agent added to its workspace, or the workspace added). */
function withPanes(rows: WorkspaceDTO[], panes: AppState["panes"]): WorkspaceDTO[] {
  const announced = Object.entries(panes);
  if (announced.length === 0) return rows;
  const listed = new Set(rows.flatMap((ws) => (ws.agents ?? []).map((a) => a.id)));
  let out = rows.map((ws) => (ws.agents?.some((a) => a.id in panes)
    ? { ...ws, agents: ws.agents.map((a) => {
        const pane = panes[a.id];
        return pane ? { ...a, window: pane.window, tmux_server: pane.tmux_server } : a;
      }) }
    : ws));
  for (const [id, { row, window, tmux_server }] of announced) {
    const agent = row?.agents?.find((a) => a.id === id);
    if (listed.has(id) || !row || !agent) continue;
    const placed = { ...agent, window, tmux_server };
    out = out.some((ws) => ws.id === row.id)
      ? out.map((ws) => (ws.id === row.id ? { ...ws, agents: [...(ws.agents ?? []), placed] } : ws))
      : [...out, { ...row, agents: [placed] }];
  }
  return out;
}

/* A pane event's `row`, where it is one (a workspace with its agents). */
function paneRow(row: unknown): WorkspaceDTO | null {
  if (typeof row !== "object" || row === null) return null;
  const ws = row as Partial<WorkspaceDTO>;
  return typeof ws.id === "string" && Array.isArray(ws.agents) ? (ws as WorkspaceDTO) : null;
}

function withAgentStatuses(rows: WorkspaceDTO[], patches: AppState["agentStatuses"]): WorkspaceDTO[] {
  if (!patches.size) return rows;
  return rows.map((ws) => (ws.agents?.some((a) => patches.has(a.id))
    ? { ...ws, agents: ws.agents.map((a) => {
        const patch = patches.get(a.id);
        return patch ? { ...a, status: patch.status, status_since: patch.status_since, deciding: patch.deciding } : a;
      }) }
    : ws));
}

/* One boundary for every live surface, including Inbox badges. Do not drop
   items merely because their agent is absent: paused sessions keep requests. */
function liveSnapshot(workspaces: WorkspaceDTO[], inbox: InboxItemDTO[], previous: string[]) {
  const past = new Set(previous);
  for (const a of workspaces.flatMap((ws) => ws.agents ?? [])) {
    if (isPastWorker(a)) past.add(a.id);
    else past.delete(a.id);
  }
  const pastWorkers = [...past];
  if (past.size === 0) return { workspaces, inbox, pastWorkers };
  return {
    pastWorkers,
    workspaces: workspaces.map((ws) => ({ ...ws, agents: ws.agents?.filter((a) => !past.has(a.id)) })),
    inbox: inbox.filter((i) => !i.agent_id || !past.has(i.agent_id)),
  };
}

function applyMessage(state: AppState, m: StreamMessage): AppState {
  switch (m.type) {
    case "event": {
      const chatPlan = m.kind === "chat.changed" && m.payload.what === "plan" && typeof m.payload.org === "string"
        && m.payload.org === (state.chat.org ?? state.chatAccount.org) && typeof m.payload.doc === "string";
      const changesLibrary = m.payload.library_refresh_deferred !== true && (chatPlan || m.kind === "visual.plan_changed"
        || m.kind === "visual.published" || m.kind === "library.plan_filed"
        || m.kind === "library.plan_archive_changed"
        || (m.kind === "visual.answered" && m.payload.option === "approved"));
      const doc = chatPlan ? m.payload.doc : m.payload.doc_id;
      const libraryDocChanges = changesLibrary && typeof doc === "string"
        ? new Map(state.libraryDocChanges).set(doc, (state.libraryDocChanges.get(doc) ?? 0) + 1)
        : state.libraryDocChanges;
      return applyEvent(
        { ...state, lastEventId: Math.max(state.lastEventId, m.id), recent: [...state.recent, m].slice(-RECENT_EVENTS),
          // Standalone chat has no stream cursor. Its notices still advance the Library's generation.
          libraryPlanEvent: changesLibrary ? Math.max(state.libraryPlanEvent, m.id || state.libraryPlanEvent + 1) : state.libraryPlanEvent,
          libraryUnscopedEvent: changesLibrary && typeof doc !== "string" ? Math.max(state.libraryUnscopedEvent, m.id) : state.libraryUnscopedEvent,
          libraryDocChanges },
        m,
      );
    }
    case "resnapshot":
      // Reads free: only the reads busy in those lanes read again (BusyReads), not the whole store.
      if (m.reason === "reads_free") return { ...state, readsFree: freedLanes(state.readsFree, m.lanes ?? []) };
      if (m.reason !== "events_lost") return { ...state, stale: true, agentStatuses: new Map() };
      // A replay gap calls for another read. The one already out can still
      // supply the first rows, and the unchanged cursor lets observers see the gap.
      return { ...state, stale: true, eventLossGeneration: state.connectionGeneration,
        eventGap: { cursor: state.lastEventId }, agentStatuses: new Map() };
    case "liveness": {
      const liveness = state.liveness + 1;
      const said = Object.fromEntries(Object.keys(m.agents).map((id) => [id, liveness]));
      if (m.gone === undefined) return { ...state, alive: { ...m.agents }, liveness, aliveAt: said };
      const alive = { ...state.alive, ...m.agents };
      const aliveAt = { ...state.aliveAt, ...said };
      for (const id of m.gone) {
        delete alive[id];
        delete aliveAt[id];
      }
      return { ...state, alive, liveness, aliveAt };
    }
    case "git":
      return {
        ...state,
        workspaces: state.workspaces.map((ws) =>
          ws.id === m.workspace_id
            ? { ...ws, ahead: m.status.ahead, behind: m.status.behind, dirty: m.status.dirty_files.length }
            : ws,
        ),
      };
    case "status":
      return { ...state, org: { bar: m.bar, notices: m.notices } };
    case "agent_events":
      // A native agent's steps: its drawn view follows them on a socket of its own (useNativeConversation).
      return state;
  }
}

function applyEvent(state: AppState, e: BusEvent): AppState {
  switch (e.kind) {
    case "inbox.changed": {
      const message = e.payload.deleted_message;
      if (!message || typeof message !== "object") return { ...state, stale: true };
      const { org, sub, conv, root, seq } = message as Record<string, unknown>;
      if (!sub || sub !== state.chat.me?.sub || org !== state.chat.org || typeof conv !== "string"
        || !Number.isSafeInteger(root) || !Number.isSafeInteger(seq)) return { ...state, stale: true };
      const key = JSON.stringify([org, conv, root, seq]);
      return { ...state, stale: true, deletedMessages: new Set(state.deletedMessages).add(key) };
    }
    case "session.changed":
      return state;
    case "local_models.job":
      return state;     // download progress: the snapshot holds nothing of it
    case "chat.changed":
      return state;     // the chat slice's (reduceChat): the snapshot holds no chat
    case "job.progress":
      // Provider install output and the engine upgrade's start are only
      // progress messages. Untagged output can come from a PR gate after sync.
      return typeof e.payload.provider === "string" || e.payload.stage === "upgrading"
        ? state : { ...state, stale: true };
    case "agent.closed":
      if (!e.agent_id) return { ...state, stale: true };
      return {
        ...state,
        stale: true,
        agentStatuses: new Map([...state.agentStatuses].filter(([id]) => id !== e.agent_id)),
        pastWorkers: e.agent_id ? [...new Set([...state.pastWorkers, e.agent_id])] : state.pastWorkers,
        workspaces: state.workspaces.map((ws) => ({ ...ws, agents: ws.agents?.filter((a) => a.id !== e.agent_id) })),
        inbox: state.inbox.filter((i) => i.agent_id !== e.agent_id),
      };
    case "agent.status": {
      const status = e.payload.status;
      if (typeof status !== "string" || !e.agent_id) return { ...state, stale: true };
      const patch = { event: e.id, began: snapshotTicket(), status, status_since: e.ts, deciding: e.payload.deciding === true };
      const agentStatuses = new Map(state.agentStatuses).set(e.agent_id, patch);
      // An agent the snapshot doesn't have yet: a session just started says so only with its status (the
      // engine has no event of its own for a new agent). Patching nothing would leave it out for good.
      if (!state.workspaces.some((ws) => ws.agents?.some((a) => a.id === e.agent_id))) return { ...state, stale: true, agentStatuses };
      return {
        ...state,
        // Status determines waiting/failed cards as well as the agent row.
        // Keep the row responsive while fetching the authoritative inbox.
        stale: true,
        agentStatuses,
        ...liveSnapshot(withAgentStatuses(state.workspaces, new Map([[e.agent_id, patch]])), state.inbox, state.pastWorkers),
      };
    }
    case "agent.pane_registered": {
      // A launch's window is up: its pane shows now; the read this asks for fills in the rest.
      const { window, tmux_server: server, row } = e.payload;
      if (!e.agent_id || typeof window !== "string" || !window) return { ...state, stale: true };
      const pane = { event: e.id, window, tmux_server: typeof server === "string" ? server : null, row: paneRow(row) };
      const panes = { ...state.panes, [e.agent_id]: pane };
      return { ...state, stale: true, panes, workspaces: withPanes(state.workspaces, panes) };
    }
    case "visual.read":
    case "visual.answered":
    case "visual.dismissed": {
      // Answered or dismissed, a visual asks nothing more; read, only when the engine says it no longer
      // waits (a question waits for its answer). Out of the Inbox and its badge at once, then read afresh.
      // ``visual_rev`` is the card's revision (a plan's verdict has the plan's own as ``rev``); an event
      // recorded before it was sent only asks for that fresh read.
      const { visual: id, visual_rev: said } = e.payload;
      if (typeof id !== "string" || typeof said !== "number" || (e.kind === "visual.read" && e.payload.pending !== false)) return { ...state, stale: true };
      // An older revision's event can come after a newer one's: the newest settled stands.
      const rev = Math.max(said, state.settledVisuals[id]?.rev ?? 0);
      return {
        ...state,
        stale: true,
        inbox: state.inbox.filter((i) => !clears(i, id, rev)),
        settledVisuals: { ...state.settledVisuals, [id]: { event: e.id, rev } },
      };
    }
    case "workspace.removed":
      return {
        ...state,
        workspaces: state.workspaces.filter((ws) => ws.id !== e.workspace_id),
        inbox: state.inbox.filter((i) => i.workspace_id !== e.workspace_id),
      };
    default:
      return { ...state, stale: true };
  }
}

export interface Store<S, A> {
  getState(): S;
  dispatch(action: A): void;
  subscribe(listener: () => void): () => void;
}

export function createStore<S, A>(reducer: (state: S, action: A) => S, initial: S): Store<S, A> {
  let state = initial;
  const listeners = new Set<() => void>();
  return {
    getState: () => state,
    dispatch(action) {
      const next = reducer(state, action);
      if (next === state) return;
      state = next;
      for (const l of [...listeners]) l();
    },
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
  };
}

export type AppStore = Store<AppState, Action>;

export const createAppStore = (initial: AppState = initialState): AppStore => createStore(reduce, initial);

function freedLanes(free: Record<string, number>, lanes: string[]): Record<string, number> {
  const next = { ...free };
  for (const lane of lanes) next[lane] = (next[lane] ?? 0) + 1;
  return next;
}

const freedCount = (free: Record<string, number>, lane: string) =>
  lane ? (free[lane] ?? 0) : Object.values(free).reduce((a, b) => a + b, 0);

/* The reads of one reader (the sync, the session lists, a goal) that the daemon answered busy: each
   waits for its lane to free (`readsFree`), so the reader reads again then, and not on news that
   another lane freed. A busy answer naming no lane waits for any. The daemon says a lane is free
   only to the events connection that was open when the read was refused, so a read refused on an
   earlier connection than the current one never hears it: it reads again instead of waiting. */
type Lanes = Pick<AppState, "readsFree" | "connectionOpens">;
type Now = Lanes & Pick<AppState, "connection">;

export class BusyReads {
  private waiting = new Map<string, number>();
  private connection = 0;     // the events connection (connectionOpens) the waits were held on

  constructor(private readonly now: () => Now) {}

  /* Where the lanes and the events connection stood as a read began: a lane that frees after that
     (even before its busy answer is handled, the events stream being a separate connection) counts
     as freed for it, and so does a new connection. */
  mark(): Lanes {
    const { readsFree, connectionOpens } = this.now();
    return { readsFree, connectionOpens };
  }

  /* What a read begun at `at` (mark()) that failed with `e` does: "error", not busy; "wait", busy, now
     waited on, with no reading again until its lane frees (freed()); "again", busy but its lane has
     freed since the read began, or another events connection has opened since (no later message
     would say so): read once more now. While no connection is open (one may have opened and dropped
     since) it waits: the one that opens next reads it again. */
  hold(e: unknown, at: Lanes): "error" | "wait" | "again" {
    const lane = busyLane(e);
    if (lane === null) return "error";
    const now = this.now();
    const count = freedCount(at.readsFree, lane);
    const moved = now.connectionOpens !== at.connectionOpens || freedCount(now.readsFree, lane) !== count;
    if (moved && now.connection === "open") return "again";
    this.connection = now.connectionOpens;
    this.waiting.set(lane, Math.min(count, this.waiting.get(lane) ?? count));
    return "wait";
  }

  get holding(): boolean {
    return this.waiting.size > 0;
  }

  /* True once a lane a held read waits on has freed, or another events connection has opened since
     it was held and is open now: read again (a read still busy holds anew). */
  freed(): boolean {
    if (!this.waiting.size) return false;
    const now = this.now();
    if (now.connection !== "open") return false;
    const lanes = [...this.waiting].some(([lane, at]) => freedCount(now.readsFree, lane) !== at);
    if (!lanes && now.connectionOpens === this.connection) return false;
    this.waiting.clear();
    return true;
  }

  /* The reads came through. */
  clear(): void {
    this.waiting.clear();
  }
}
