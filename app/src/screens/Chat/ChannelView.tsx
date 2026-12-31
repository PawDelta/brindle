/* A channel or direct conversation: header, messages, composer and the thread panel
   (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10, UC-13, UC-15, UC-35).
   Its messages come from the daemon's cache and update by event (useChat.ts): a message that arrives
   shows without a reload, once. Plans and threads share a rail that replaces the conversation in narrow windows. */

import { useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import type { Route } from "../../routes";
import { inFront } from "../../lib/inFront";
import { chatDraftKey, chatWindow, type ChatConvDTO, type ChatHitDTO, type ChatNotice, type ChatPostDTO } from "../../store/chat";
import { chatAccountFresh, chatOffForOrg } from "../../store/chatAccount";
import { ChatSetupPrompt } from "./ChatSetupPrompt";
import { plansPanelOpen, saveLastConv, savePlansPanelOpen } from "../../store/storage";
import { useAppState, useStore } from "../../store/useStore";
import { Composer, useDraftLink, useDraftText } from "../Session/Chat/Composer";
import { TeamChatDrop } from "./TeamChatDrop";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { useRailWidth } from "../Session/Visuals/ReviewRail";
import { ChannelHeader } from "./ChannelHeader";
import { conflictOf } from "./conflict";
import { LibraryLink, planMentions, ShareLocalPlan, useLinkableDocs } from "./LibraryLink";
import { Members } from "./Members";
import { MessageList, type Chosen } from "./MessageList";
import { MessageRow } from "./MessageRow";
import { PendingRow, useAccountGuard, useChatSend } from "./Pending";
import { ChatPeopleProvider, readPeople, ShareLinkedPlan, useChatFeature, useDirectoryAccount } from "./people";
import { convTitle, privateTo, useConvTitle, useDirectPeople } from "./sidebarPeople";
import { useNoSessionsHere } from "./useRepoChannels";
import { PlansPanel } from "./PlansPanel";
import { RequestPlanPanel } from "./PlanDetail";
import { ReplyBox } from "./ReplyBox";
import { ChatReactions } from "./Reactions";
import { SearchBar } from "./SearchBar";
import { ThreadPanel } from "./ThreadPanel";
import { ChatScope, useChatWindow, useScrollTarget } from "./useChat";

export interface ChannelViewProps {
  client: DaemonClient;
  conv: string;
  thread?: number;
  at?: number;
  visit?: number;
  navigate(route: Route): void;
  refresh?(): Promise<void>;
}

export function ChannelView(props: ChannelViewProps): ReactElement {
  return <ChatScope client={props.client}><Channel key={props.conv} {...props} /></ChatScope>;
}

function Channel({ client, conv, thread, at, visit, navigate, refresh }: ChannelViewProps): ReactElement {
  const row = useAppState((s) => s.chat.convs[conv]);
  const chat = useAppState((s) => s.chat.on);
  const whyOff = useAppState((s) => s.chat.whyOff);
  const offForOrg = useAppState((s) => chatOffForOrg(s.chat));
  // Another person or organization signing in directly gets a fresh view: its windows were dropped by the store.
  const account = useAppState((s) => `${s.chat.gen}:${chatDraftKey(s.chat, conv)}:${s.chat.rejoins.get(conv)}`);
  const { folded } = useRailWidth(1160, "window");
  const { fresh: stillViewing } = useAccountGuard();

  const unavailable = useAppState((s) => s.chat.link === "unavailable");

  if (offForOrg) return <div className="p-6" data-testid="channel-view" data-state="off"><ChatSetupPrompt navigate={navigate} /></div>;
  if (!row) {
    const state = unavailable ? "unavailable" : chat ? "missing" : whyOff ? "off" : "loading";
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-8 text-[13.5px] text-ink-3" data-testid="channel-view" data-state={state} role="status">
        {state === "unavailable" ? LINK_SAYS.unavailable : state === "missing" ? "This conversation isn't one you can open." : state === "off" ? "Team chat is off." : "Opening…"}
      </div>
    );
  }
  return (
    <div className="flex min-h-0 min-w-0 flex-1" data-testid="channel-view" data-state="open">
      <Open key={account} client={client} row={row} thread={thread} at={at} visit={visit} navigate={navigate} folded={folded} refresh={refresh}
        onLeft={() => { if (stillViewing()) navigate({ screen: "channels" }); }} />
    </div>
  );
}

/* A normal start passes through "connecting", and a new message through "behind": neither is said
   before it has lasted this long. */
export const LINK_GRACE_MS = 4000;

const LINK_SAYS = {
  unavailable: "Team chat isn't available on this server yet.",
  offline: "Not connected to Team chat: newer messages may be missing.",
  connecting: "Still connecting to Team chat: newer messages may be missing.",
  behind: "Some messages haven't arrived yet.",
};

/* Above a conversation whose messages may not all be there: why. */
export function LinkNotice({ conv, thread = false }: { conv: string; thread?: boolean }) {
  const state = useAppState((s) => s.chat.link !== "live" ? s.chat.link : s.chat.convs[conv]?.behind ? "behind" : null);
  const passing = state === "connecting" || state === "behind";
  const [lasted, setLasted] = useState(false);
  useEffect(() => {
    if (!passing) return;
    const timer = setTimeout(() => setLasted(true), LINK_GRACE_MS);
    return () => {
      clearTimeout(timer);
      setLasted(false);
    };
  }, [passing]);
  if (!state || (passing && !lasted)) return null;
  return (
    <p role="status" data-testid="link-notice" data-state={state} className={`shrink-0 border-b border-line bg-surface-2 py-1.5 text-xs text-ink-2 ${thread ? "px-4" : "px-6"}`}>
      {LINK_SAYS[state]}
    </p>
  );
}

/* A thread's cached tail can have a newer reply than the channel's summary. */
function Replies({ conv, message, count, onOpen }: { conv: string; message: ChatPostDTO; count: number; onOpen(trigger: HTMLButtonElement): void }) {
  const newest = useAppState((s) => chatWindow(s.chat, conv, message.seq)?.messages.at(-1));
  const knownAt = newest && newest.seq >= count && !newest.deleted ? newest.at : undefined;
  return <ReplyBox count={count} at={Math.max(knownAt ?? 0, message.last_reply_at ?? 0)} onOpen={onOpen} />;
}

function Open({ client, row, thread, at, visit, navigate, folded, refresh, onLeft }: Omit<ChannelViewProps, "conv"> & {
  row: ChatConvDTO; folded: boolean; onLeft(): void;
}) {
  const store = useStore();
  const conv = row.conv;
  const { fresh, requireAccount } = useAccountGuard(conv);
  const current = () => fresh() ? store.getState().chat.convs[conv] : undefined;
  const me = useAppState((s) => s.chat.me?.sub ?? "");
  const hold = useChatWindow(client, conv);
  const w = hold.window;
  const draftKey = useAppState((s) => chatDraftKey(s.chat, conv));
  const [text, setText] = useDraftText(draftKey);
  const [linked, setLinked] = useDraftLink(draftKey);
  const pickLink = (doc: AnalysisDoc) => { if (fresh()) setLinked(doc); };
  const send = useChatSend(client, conv, undefined, () => linked?.id ?? null, () => people?.notified);
  const [members, setMembers] = useState(false);
  // Under the header: where the search field's filters and results are drawn.
  const [searchDrop, setSearchDrop] = useState<HTMLElement | null>(null);
  // Keep the boundary from this opening even after looking at the end marks it read.
  const [openingUnread] = useState(() => {
    const after = row.read_seq ?? 0;
    return row.type === "channel" && (row.unread ?? ((row.head ?? 0) > after)) ? { after, through: row.head } : undefined;
  });
  // The Library board opened from the sidebar shows this channel's order (UC-46): the last channel opened.
  useEffect(() => {
    if (row.type === "channel") saveLastConv(conv);
  }, [conv, row.type]);
  // The thread open beside the channel, and the message brought into view; the route's when it changes.
  // `at` names a row of the log the route opens: the thread's (a reply, numbered by thread_seq, which can
  // equal a channel message's seq) when a thread is open, else the channel's.
  const [root, setRoot] = useState(thread);
  const [widePlansOpen, setWidePlansOpen] = useState(() => plansPanelOpen() ?? false);
  const [narrowPlansOpen, setNarrowPlansOpen] = useState(false);
  const [requestPlan, setRequestPlan] = useState<Extract<Route, { screen: "shared-design" }>>();
  const requestNavigate = (route: Route) => {
    if (route.screen === "shared-design" && route.workRequest && route.planOffer) setRequestPlan(route);
    else navigate(route);
  };
  if (!folded && narrowPlansOpen) setNarrowPlansOpen(false);
  const plansVisible = row.type === "channel" && (folded ? narrowPlansOpen : widePlansOpen) && root === undefined;
  const conversationHidden = folded && (root !== undefined || plansVisible || !!requestPlan);
  const conversation = useRef<HTMLElement>(null);
  const threadTrigger = useRef<{ seq: number; button: HTMLButtonElement }>(null);
  const plansTrigger = useRef<HTMLButtonElement>(null);
  const restorePlansFocus = useRef(false);
  useLayoutEffect(() => {
    if (root !== undefined || conversationHidden) return;
    const opener = threadTrigger.current;
    if (opener) {
      // A first reply replaces the row's Reply action with the reply summary.
      const button = opener.button.isConnected ? opener.button
        : conversation.current?.querySelector<HTMLButtonElement>(`[data-seq="${opener.seq}"] [data-thread-trigger]`);
      (button ?? conversation.current)?.focus();
    } else if (restorePlansFocus.current) {
      plansTrigger.current?.focus();
    }
    threadTrigger.current = null;
    restorePlansFocus.current = false;
  }, [root, conversationHidden, plansVisible]);
  // Each pick (a route, a hit) is a new object: picking the same row again scrolls to it again.
  const picked = (seq: number | undefined): Chosen | undefined => (seq === undefined ? undefined : { seq });
  const [target, setTarget] = useState(() => picked(thread ? undefined : at));
  const [replyAt, setReplyAt] = useState(() => picked(thread ? at : undefined));
  const [route, setRoute] = useState({ thread, at, visit });
  const targetChanged = route.thread !== thread || route.at !== at;
  if (targetChanged || route.visit !== visit) {
    setRoute({ thread, at, visit });
    if (folded || targetChanged) setRequestPlan(undefined);
    if (targetChanged) {
      setRoot(thread);
      setTarget(picked(thread ? undefined : at));
      setReplyAt(picked(thread ? at : undefined));
      if (!thread && at !== undefined) setNarrowPlansOpen(false);
    }
  }
  // A message older than the window's rows is read in before it is scrolled to.
  const loaded = !!w?.loaded;
  const through = hold.through;
  const scrollTarget = useScrollTarget(hold, target);
  // The panel reads its parent from the channel, without moving the channel's scroll target.
  useEffect(() => {
    if (root !== undefined && loaded) void through(root);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [root, loaded, conv]);

  const openThread = (seq: number, trigger: HTMLButtonElement) => {
    threadTrigger.current = { seq, button: trigger };
    setRoot(seq);
    setReplyAt(undefined);
    navigate({ screen: "chat", conv, thread: seq });
  };
  const closeThread = () => {
    setRoot(undefined);
    setReplyAt(undefined);
    navigate({ screen: "chat", conv });
  };
  const changePlans = (open: boolean) => {
    restorePlansFocus.current = !open;
    if (folded) {
      setNarrowPlansOpen(open);
    } else {
      setWidePlansOpen(open);
      savePlansPanelOpen(open);
    }
  };
  const applyEdit = (next: ChatConvDTO) => {
    const latest = current();
    if (!latest || next.conv !== conv || (latest.version ?? 0) > (next.version ?? row.version ?? 0)) return false;
    // The server can return a whole conversation. Keep fields changed locally while the request was out.
    const merged = { ...latest };
    const apply = <K extends keyof ChatConvDTO>(key: K) => {
      if (key === "version" || latest[key] === row[key]) merged[key] = next[key];
    };
    (Object.keys(next) as (keyof ChatConvDTO)[]).forEach(apply);
    store.dispatch({ type: "chat_conv", conv, row: merged });
    return true;
  };
  const editChannel = async (change: { name: string } | { topic: string }, version: number) => {
    try {
      const next = await client.chatPatch(conv, { ...change, if_version: version }, requireAccount());
      applyEdit(next);
      return null;
    } catch (e) {
      const now = conflictOf(e);
      if (now?.conv === conv) {
        if (now.version == null) return now;
        if (applyEdit(now)) return now;
        const latest = current();
        if (latest) return latest;
      }
      throw e;
    }
  };
  const leave = async () => {
    const account = requireAccount();
    const membership = store.getState().chat.rejoins.get(conv);
    await client.chatRemoveMember(conv, account.sub, account);
    const chat = store.getState().chat;
    if (!chatAccountFresh(chat, account) || chat.rejoins.get(conv) !== membership) return;
    if (chat.convs[conv]) store.dispatch({ type: "chat_conv", conv, row: null });
    onLeft();
  };
  const openHit = (hit: ChatHitDTO, trigger: HTMLButtonElement) => {
    if (!hit.conv || hit.conv !== conv) {
      if (hit.conv) navigate({ screen: "chat", conv: hit.conv, ...(hit.root ? { thread: hit.root } : {}), ...(hit.seq ? { at: hit.seq } : {}) });
      return;
    }
    if (hit.root) {
      // A reply: its thread opens on it (the reply's seq is the thread's, not the channel's).
      threadTrigger.current = { seq: hit.root, button: trigger };
      setRoot(hit.root);
      setTarget(undefined);
      setReplyAt(picked(hit.seq));
      navigate({ screen: "chat", conv, thread: hit.root, ...(hit.seq ? { at: hit.seq } : {}) });
    } else setTarget(picked(hit.seq));
  };
  const title = useConvTitle()(row);
  const channel = row.type === "channel";
  const noSessions = useNoSessionsHere(client, row);
  const privacy = privateTo(useDirectPeople()(row));
  // A kept window is shown as it is while it is read again.
  const loading = !w?.loaded || (!w.restored && (w.stale || row.behind || w.watermark < Math.max(row.head ?? 0, w.head ?? 0)));
  const markRead = useReadMarker(client, row);
  const people = useMentionPeople(client, row);
  // The whole Library is read only once something needs it: the link picker, or an "@" that offers plans.
  const [docsWanted, setDocsWanted] = useState(false);
  const library = useLinkableDocs(client, conv, docsWanted && row.state !== "archived");
  const linkable = { ...library, refresh: () => { setDocsWanted(true); library.refresh(); } };
  const mentioning = text.includes("@");
  useEffect(() => {
    if (mentioning) linkable.refresh();
    // refresh is new on each render; only the "@" asks.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mentioning]);
  const mute = async (muted: boolean) => {
    const next = await client.chatPrefs(conv, { muted }, requireAccount());
    const latest = current();
    if (latest && next.muted != null) store.dispatch({ type: "chat_conv", conv, row: { ...latest, muted: next.muted } });
  };
  // A notice's Add (UC-22): the person joins and is told of that message.
  const addFromNotice = (seq: number) => (n: ChatNotice) => {
    if (!n.sub) return Promise.reject(new Error("Nobody to add."));
    return client.chatAddMembers(conv, [{ kind: "person", id: n.sub }], seq, requireAccount());
  };

  return (
    <ChatPeopleProvider client={client} conv={conv} channel={channel ? title : undefined} head={row.head} behind={row.behind}>
      <ChatReactions client={client} conv={conv}>
      <ShareLocalPlan client={client} sharing={linkable.sharing} closeShare={linkable.closeShare} />
      <section ref={conversation} tabIndex={-1} hidden={conversationHidden} className={conversationHidden ? "hidden" : "flex min-h-0 min-w-0 flex-1 flex-col"}
        aria-label={row.type === "channel" ? `#${title}` : title}>
        <TeamChatDrop enabled={row.state !== "archived" && !conversationHidden}>{(drop) => <>
        <ChannelHeader conv={row} onMembers={() => setMembers(true)}
          search={<SearchBar client={client} conv={conv} onOpen={openHit} drop={searchDrop} />}
          onEdit={channel ? editChannel : undefined} onLeave={channel && me && !row.company ? leave : undefined}
          note={noSessions ? "You have no sessions in this repository" : undefined}
          onSlackSettings={() => navigate({ screen: "settings", tab: "general", section: "integrations" })}
          onMute={mute} plansOpen={plansVisible && !requestPlan} plansButtonRef={plansTrigger} onPlans={(e) => {
            if (!folded) e.currentTarget.focus();
            if (root !== undefined) {
              threadTrigger.current = null;
              closeThread();
            }
            changePlans(!plansVisible || !!requestPlan);
            setRequestPlan(undefined);
          }} />
        <div ref={setSearchDrop} className="shrink-0" />
        <LinkNotice conv={conv} />
        {hold.failed && <p role="alert" data-state="failed" className="px-6 py-1.5 text-xs text-sap">Couldn't read this conversation just now.</p>}
        <MessageList
          label="Messages"
          visible={!conversationHidden}
          messages={w?.messages ?? []}
          pending={w?.pending ?? []}
          more={w?.more ?? false}
          onOlder={hold.older}
          gaps={w?.gaps}
          onNewer={hold.newer}
          readSeq={row.read_seq ?? 0}
          openingUnread={openingUnread}
          onEnd={markRead}
          watermark={w?.watermark}
          restored={w?.restored}
          at={scrollTarget}
          renderRow={(m, continued) => (
            <MessageRow message={m} me={me} continued={continued} threadOpen={root === m.seq} client={client} navigate={requestNavigate} onNotice={addFromNotice(m.seq)}
              onReply={(trigger) => openThread(m.seq, trigger)}
              onEdit={(t) => client.chatEdit(conv, m.seq, t, undefined, requireAccount())}
              onDelete={() => client.chatDelete(conv, m.seq, undefined, requireAccount())}
              footer={m.replies ? <Replies conv={conv} message={m} count={m.replies} onOpen={(trigger) => openThread(m.seq, trigger)} /> : null} />
          )}
          renderPending={(p) => <PendingRow client={client} pending={p} me={me} />}
          empty={hold.failed ? null : loading
            ? <p role="status" className="py-6 pl-10 text-sm text-ink-3" data-state="loading">Loading messages…</p>
            : <p className="py-6 pl-10 text-sm text-ink-3" data-state="empty">{channel
              ? <button type="button" className="text-ink underline underline-offset-[3px]" onClick={() => setMembers(true)}>Add people or link a repository.</button>
              : `No messages yet.${privacy ? ` This conversation is ${privacy}.` : ""}`}</p>}
        />
        <div className="w-full shrink-0 px-6 pb-6 pt-2">
          <Composer compact="message" value={text} onText={setText} onSend={send} {...drop}
            placeholder={row.state === "archived" ? "This channel is read-only" : `Message ${row.type === "channel" ? "#" : ""}${title}`}
            draftKey={draftKey} disabled={row.state === "archived"} people={planMentions(people, linkable, pickLink)}
            above={linked && <ShareLinkedPlan key={linked.id} client={client} conv={conv} doc={linked.id} />}
            addSlot={(visible, onClose) => <LibraryLink {...linkable} client={client} conv={conv} channelDocs={new Set([...linkable.channelDocs, ...(w?.messages ?? []).flatMap((m) => (m.library ?? []).map((d) => d.doc))])} visible={visible} onClose={onClose} onLink={pickLink} disabled={row.state === "archived"} />} />
        </div>
        </>}</TeamChatDrop>
      </section>
      {root !== undefined && !(folded && requestPlan) && <ThreadPanel key={root} client={client} conv={conv} root={root} people={people} linkable={linkable} at={replyAt} onClose={closeThread} folded={folded} navigate={requestNavigate} />}
      {requestPlan && <RequestPlanPanel key={requestPlan.doc} client={client} doc={requestPlan.doc} folded={folded}
        onClose={() => setRequestPlan(undefined)} onOpen={() => navigate(requestPlan)} />}
      {plansVisible && !requestPlan && <PlansPanel client={client} channel={row} messages={w?.messages} folded={folded} onClose={() => changePlans(false)}
        navigate={navigate} refresh={refresh} onLink={(doc) => { pickLink(doc); if (folded) changePlans(false); }} />}
      {members && <Members client={client} conv={row} onClose={() => setMembers(false)} navigate={navigate}
        onGroup={(made) => {
          if (!current()) return;
          setMembers(false);
          const existing = store.getState().chat.convs[made.conv];
          store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...existing } });
          navigate({ screen: "chat", conv: made.conv });
        }} />}
      </ChatReactions>
    </ChatPeopleProvider>
  );
}

/* The read marker (c2, UC-60): the conversation open, in front and scrolled to its end moves it to the
   newest message shown, with at most one request in flight. The daemon updates its cache at once and its
   outbox sends it on, so the mark clears on every machine. The list checks again on window focus, and a
   read that failed is asked again once the conversation rows are refreshed.
   With `root`, it is that thread's marker (the replies' own
   numbering), which the conversation's row does not hold: what was sent is kept here. */
export function useReadMarker(client: DaemonClient, row: Pick<ChatConvDTO, "conv">, root?: number): (seq: number | null) => void {
  const store = useStore();
  const conv = row.conv;
  const { fresh, requireAccount } = useAccountGuard(conv);
  const currentRow = () => fresh() ? store.getState().chat.convs[conv] : undefined;
  // `again`: the failed read's own flush, which asks nothing once its account or membership is gone.
  const state = useRef({ want: 0, sent: 0, sending: false, again: undefined as (() => void) | undefined });
  const convs = useAppState((s) => s.chat.convs);
  useEffect(() => state.current.again?.(), [convs]);

  const flush = () => {
    const s = state.current;
    const current = currentRow();
    if (!current || s.sending || s.want <= (root ? s.sent : current.read_seq ?? 0) || !inFront()) return;
    const seq = s.want;
    const asked = store.getState().chat.convs;
    s.sending = true;
    s.again = undefined;
    client.chatRead(conv, seq, root, requireAccount()).then((next) => {
      const latest = currentRow();
      if (!latest) return;
      // A thread's marker leaves the conversation's own mark as it was.
      if (root) {
        s.sent = Math.max(s.sent, seq);
        store.dispatch({ type: "chat_read", conv, root, read_seq: seq, mentions: 0 });
      } else {
        const read_seq = next.read_seq ?? seq;
        if (read_seq > (latest.read_seq ?? 0)) {
          const mentions = latest.mentions !== current.mentions && (latest.head ?? 0) > read_seq ? latest.mentions : next.mentions;
          store.dispatch({ type: "chat_read", conv, read_seq, mentions: mentions ?? 0, head: next.head, unread: next.unread, unread_messages: next.unread_messages, behind: next.behind });
        }
      }
    }, () => {
      // Not taken now: the next look at the end, or refresh of the rows, asks again.
      s.again = flush;
    }).finally(() => {
      s.sending = false;
      // The rows may have been refreshed while the failed read was out.
      if (s.want > seq || (s.again && store.getState().chat.convs !== asked)) flush();
    });
  };

  return (seq: number | null) => {
    const s = state.current;
    if (seq === null) {
      s.want = 0;
      return;
    }
    // The same end can still be unread after a failed PUT. flush checks acknowledgements and in-flight work.
    if (seq < s.want) return;
    s.want = seq;
    flush();
  };
}

/* The most people one picker read returns (the server's CHAT_PEOPLE_MAX). */
const PICKER_MAX = 50;

/* The mention picker's rows for a conversation (c2, UC-20, UC-22): its members, and people in the
   organization outside it (a channel only: a direct conversation's members are fixed). Read once a
   conversation opens; until then the picker stays closed. */
export function useMentionPeople(client: DaemonClient, row: ChatConvDTO): MentionScope | undefined {
  const [scope, setScope] = useState<{ conv: string; swept: number; scope: MentionScope } | null>(null);
  const swept = useAppState((s) => s.chat.swept);
  const conv = row.conv;
  const channel = row.type === "channel";
  const title = channel ? convTitle(row) : undefined;
  const currentAccount = useDirectoryAccount(conv);
  const store = useStore();
  const me = useAppState((s) => s.chat.me?.sub);
  const brindle = useChatFeature("brindle");
  /* A member added or removed is an event in the channel's log: the daemon drops its kept directory as it
     applies it, so the list (and the @here count) is read again when the log moves and once applied. */
  const { head, behind } = row;
  useEffect(() => {
    let live = true;
    Promise.resolve().then(() => {
      const account = currentAccount();
      return live && account ? readPeople(store, client, conv, account) : null;
    }).then((got) => {
      if (!live || !got || !currentAccount()) return;
      // @brindle is offered in channels only, and only by a server that has it.
      const rows = (got.people ?? []).filter((p) => (p.kind ?? "person") === "person" && p.sub && p.handle && (!p.ai || (channel && brindle)));
      // Who @here reaches: everyone here but the sender. A list the server cut short can't say.
      const reached = channel && (got.people ?? []).length < PICKER_MAX
        ? rows.filter((p) => p.member !== false && !p.ai && p.sub !== me).length : undefined;
      setScope({ conv, swept, scope: { repliesReach: false, here: channel, channel: title, askElsewhere: !channel && brindle,
        notified: reached,
        people: rows.filter((p) => p.member !== false || channel)
          .map((p) => ({ key: p.sub!, name: p.handle!, full: p.name && p.name !== p.handle ? p.name : undefined, ai: p.ai,
            self: p.sub === me, group: p.member === false ? "outside" as const : "member" as const })) } });
    }, () => {
      // The picker stays closed; a typed @handle still goes as text.
    });
    return () => { live = false; };
  }, [store, client, conv, channel, title, currentAccount, me, brindle, head, behind, swept]);
  // People read before rows may have been lost are not offered.
  return scope?.conv === conv && scope.swept === swept ? scope.scope : undefined;
}
