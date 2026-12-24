/* A channel or direct conversation: header, messages, composer and the thread panel
   (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10, UC-13, UC-15, UC-35).
   Its messages come from the daemon's cache and update by event (useChat.ts): a message that arrives
   shows without a reload, once. A thread opens in the rail beside it (or under it, in a narrow window). */

import { useEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import type { Route } from "../../routes";
import { quiet } from "../../components/ui";
import { inFront } from "../../lib/inFront";
import { chatDraftKey, chatWindow, type ChatConvDTO, type ChatHitDTO, type ChatNotice } from "../../store/chat";
import { saveLastConv } from "../../store/storage";
import { useAppState, useStore } from "../../store/useStore";
import { Composer, useDraftLink, useDraftText } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { useRailWidth } from "../Session/Visuals/ReviewRail";
import { ChannelHeader, MuteToggle, convTitle } from "./ChannelHeader";
import { conflictOf } from "./conflict";
import { LibraryLink } from "./LibraryLink";   // l2
import { Members } from "./Members";
import { MessageList, type Chosen } from "./MessageList";
import { MessageRow } from "./MessageRow";
import { PendingRow, useAccountGuard, useChatSend } from "./Pending";
import { ChatPeopleProvider, useChatFeature, useDirectoryAccount } from "./people";
import { ReplyBox } from "./ReplyBox";
import { SearchBar } from "./SearchBar";
import { ThreadPanel } from "./ThreadPanel";
import { ChatScope, useChatWindow, useScrollTarget } from "./useChat";

export interface ChannelViewProps {
  client: DaemonClient;
  conv: string;
  thread?: number;
  at?: number;
  navigate(route: Route): void;
}

export function ChannelView(props: ChannelViewProps): ReactElement {
  return <ChatScope client={props.client}><Channel key={props.conv} {...props} /></ChatScope>;
}

function Channel({ client, conv, thread, at, navigate }: ChannelViewProps): ReactElement {
  const row = useAppState((s) => s.chat.convs[conv]);
  const chat = useAppState((s) => s.chat.on);
  const whyOff = useAppState((s) => s.chat.whyOff);
  // Another person or organization signing in directly gets a fresh view: its windows were dropped by the store.
  const account = useAppState((s) => `${s.chat.gen}:${chatDraftKey(s.chat, "")}`);
  const { setHost, folded } = useRailWidth();

  const unavailable = useAppState((s) => s.chat.link === "unavailable");

  // This conversation is on screen until this unmounts (it is keyed by it), with or without its row: a channel
  // being left can leave the cache before the reply.
  const shown = useRef(true);
  useEffect(() => {
    shown.current = true;
    return () => { shown.current = false; };
  }, []);

  if (!row) {
    const state = unavailable ? "unavailable" : chat ? "missing" : whyOff ? "off" : "loading";
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-8 text-[13.5px] text-ink-3" data-testid="channel-view" data-state={state} role="status">
        {state === "unavailable" ? LINK_SAYS.unavailable : state === "missing" ? "This conversation isn't one you can open." : state === "off" ? "Team chat is off." : "Opening…"}
      </div>
    );
  }
  return (
    <div ref={setHost} className={`flex min-h-0 min-w-0 flex-1 ${folded ? "flex-col" : "flex-row"}`} data-testid="channel-view" data-state="open">
      <Open key={account} client={client} row={row} thread={thread} at={at} navigate={navigate} folded={folded} stillShown={() => shown.current} />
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
export function LinkNotice({ conv }: { conv: string }) {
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
    <p role="status" data-testid="link-notice" data-state={state} className="shrink-0 border-b border-line bg-surface-2 px-4 py-1.5 text-[12.5px] text-ink-2">
      {LINK_SAYS[state]}
    </p>
  );
}

/* The footer under a message with replies. The conversation's row holds only when the last one came, so
   its author is named while the thread's window holds it (a thread counts its replies by thread_seq). */
function Replies({ conv, root, count, at, onOpen }: { conv: string; root: number; count: number; at?: number | null; onOpen(): void }) {
  const newest = useAppState((s) => { const rows = chatWindow(s.chat, conv, root)?.messages; return rows?.[rows.length - 1]; });
  const known = newest && newest.seq >= count && !newest.deleted ? newest : undefined;
  return <ReplyBox count={count} last={known ?? (at ? { seq: 0, at } : undefined)} onOpen={onOpen} />;
}

function Open({ client, row, thread, at, navigate, folded, stillShown }: { client: DaemonClient; row: ChatConvDTO; thread?: number; at?: number; navigate(route: Route): void; folded: boolean; stillShown(): boolean }) {
  const store = useStore();
  const conv = row.conv;
  const brindle = useChatFeature("brindle");
  const { fresh, requireAccount } = useAccountGuard(conv);
  const current = () => fresh() ? store.getState().chat.convs[conv] : undefined;
  const me = useAppState((s) => s.chat.me?.sub ?? "");
  const hold = useChatWindow(client, conv);
  const w = hold.window;
  const draftKey = useAppState((s) => chatDraftKey(s.chat, conv));
  const [text, setText] = useDraftText(draftKey);
  const [linked, setLinked] = useDraftLink(draftKey);
  const send = useChatSend(client, conv, undefined, () => linked?.id ?? null, () => people?.notified);
  const [members, setMembers] = useState(false);
  const [searching, setSearching] = useState(false);
  // The Library board opened from the sidebar shows this channel's order (UC-46): the last channel opened.
  useEffect(() => {
    if (row.type === "channel") saveLastConv(conv);
  }, [conv, row.type]);
  // The thread open beside the channel, and the message brought into view; the route's when it changes.
  // `at` names a row of the log the route opens: the thread's (a reply, numbered by thread_seq, which can
  // equal a channel message's seq) when a thread is open, else the channel's.
  const [root, setRoot] = useState(thread);
  // Each pick (a route, a hit) is a new object: picking the same row again scrolls to it again.
  const picked = (seq: number | undefined): Chosen | undefined => (seq === undefined ? undefined : { seq });
  const [target, setTarget] = useState(() => picked(thread ? undefined : at));
  const [replyAt, setReplyAt] = useState(() => picked(thread ? at : undefined));
  const [route, setRoute] = useState({ thread, at });
  if (route.thread !== thread || route.at !== at) {
    setRoute({ thread, at });
    setRoot(thread);
    setTarget(picked(thread ? undefined : at));
    setReplyAt(picked(thread ? at : undefined));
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

  const openThread = (seq: number) => {
    setRoot(seq);
    setReplyAt(undefined);
    navigate({ screen: "chat", conv, thread: seq });
  };
  const closeThread = () => {
    setRoot(undefined);
    setReplyAt(undefined);
    navigate({ screen: "chat", conv });
  };
  const applyRename = (next: ChatConvDTO) => {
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
  const rename = async (name: string, version: number) => {
    try {
      const next = await client.chatPatch(conv, { name, if_version: version }, requireAccount());
      applyRename(next);
      return null;
    } catch (e) {
      const now = conflictOf(e);
      if (now?.conv === conv) {
        if (now.version == null) return now;
        if (applyRename(now)) return now;
        const latest = current();
        if (latest) return latest;
      }
      throw e;
    }
  };
  const openHit = (hit: ChatHitDTO) => {
    if (!hit.conv || hit.conv !== conv) {
      if (hit.conv) navigate({ screen: "chat", conv: hit.conv, ...(hit.root ? { thread: hit.root } : {}), ...(hit.seq ? { at: hit.seq } : {}) });
      return;
    }
    if (hit.root) {
      // A reply: its thread opens on it (the reply's seq is the thread's, not the channel's).
      setRoot(hit.root);
      setTarget(undefined);
      setReplyAt(picked(hit.seq));
      navigate({ screen: "chat", conv, thread: hit.root, ...(hit.seq ? { at: hit.seq } : {}) });
    } else setTarget(picked(hit.seq));
  };
  const title = convTitle(row);
  const markRead = useReadMarker(client, row);
  const people = useMentionPeople(client, row);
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
    <ChatPeopleProvider client={client} conv={conv} channel={row.type === "channel" ? title : undefined}>
      <section className="flex min-h-0 min-w-0 flex-1 flex-col" aria-label={row.type === "channel" ? `#${title}` : title}>
        <ChannelHeader conv={row} onMembers={() => setMembers(true)} onSearch={() => setSearching((now) => !now)}
          onRename={row.type === "channel" && !row.company ? rename : undefined}
          slots={<>
            <MuteToggle conv={row} onMute={mute} />
            {/* UC-45: the channel's board, in this channel's order. */}
            {row.type === "channel" && <button type="button" className={quiet} data-testid="channel-library" onClick={() => navigate({ screen: "knowledge", view: "docs", conv })}>Library</button>}
          </>} />
        {searching && <SearchBar client={client} conv={conv} onOpen={openHit} />}
        <LinkNotice conv={conv} />
        {hold.failed && <p role="alert" data-state="failed" className="px-5 py-1.5 text-[12.5px] text-sap">Couldn't read this conversation just now.</p>}
        <MessageList
          label="Messages"
          messages={w?.messages ?? []}
          pending={w?.pending ?? []}
          more={w?.more ?? false}
          onOlder={hold.older}
          gaps={w?.gaps}
          onNewer={hold.newer}
          readSeq={row.read_seq ?? 0}
          onEnd={markRead}
          watermark={w?.watermark}
          at={scrollTarget}
          renderRow={(m) => (
            <MessageRow message={m} me={me} client={client} navigate={navigate} onNotice={addFromNotice(m.seq)}
              onReply={() => openThread(m.seq)}
              onEdit={(t) => client.chatEdit(conv, m.seq, t, undefined, requireAccount())}
              onDelete={() => client.chatDelete(conv, m.seq, undefined, requireAccount())}
              footer={m.replies ? <Replies conv={conv} root={m.seq} count={m.replies} at={m.last_reply_at} onOpen={() => openThread(m.seq)} /> : null} />
          )}
          renderPending={(p) => <PendingRow client={client} pending={p} me={me} />}
          empty={w && !w.stale && !row.behind && <p className="px-5 py-6 text-[13px] text-ink-3" data-state="empty">No messages yet. Say hello.</p>}
        />
        <div className="shrink-0 px-4 pb-4">
          <Composer value={text} onText={setText} onSend={send}
            placeholder={`Message ${row.type === "channel" ? "#" : ""}${title}${brindle && row.type === "channel" ? " · type @ for a person or @brindle" : ""}`}
            draftKey={draftKey} busy={row.state === "archived"} people={people}
            addSlot={<LibraryLink client={client} conv={conv} linked={linked} onLink={setLinked} disabled={row.state === "archived"} />} />
        </div>
      </section>
      {root !== undefined && <ThreadPanel key={root} client={client} conv={conv} root={root} people={people} at={replyAt} onClose={closeThread} folded={folded} navigate={navigate} />}
      {members && <Members client={client} conv={row} onClose={() => setMembers(false)} navigate={navigate} stillShown={stillShown}
        onGroup={(made) => {
          if (!current()) return;
          setMembers(false);
          const existing = store.getState().chat.convs[made.conv];
          store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...existing } });
          navigate({ screen: "chat", conv: made.conv });
        }} />}
    </ChatPeopleProvider>
  );
}

/* At most one read marker a second per conversation (spec.md 5.7). */
export const READ_EVERY_MS = 1000;

/* The read marker (c2, UC-60): the conversation open, in front and scrolled to its end moves it to the
   newest message shown, never back, at most once a second; the daemon updates its cache at once and its
   outbox sends it on, so the mark clears on every machine. Shown while the app is behind another window,
   it waits until the app is in front again. With `root`, it is that thread's marker (the replies' own
   numbering), which the conversation's row does not hold: what was sent is kept here. */
export function useReadMarker(client: DaemonClient, row: Pick<ChatConvDTO, "conv">, root?: number): (seq: number | null) => void {
  const store = useStore();
  const conv = row.conv;
  const { fresh, requireAccount } = useAccountGuard(conv);
  const currentRow = () => fresh() ? store.getState().chat.convs[conv] : undefined;
  const state = useRef({ want: 0, sent: 0, sentAt: 0, sending: false, later: undefined as ReturnType<typeof setTimeout> | undefined });

  const flush = () => {
    const s = state.current;
    s.later = undefined;
    const current = currentRow();
    if (!current || s.sending || s.want <= (root ? s.sent : current.read_seq ?? 0) || !inFront()) return;
    const since = Date.now() - s.sentAt;
    if (since < READ_EVERY_MS) {
      const wait = READ_EVERY_MS - since;
      s.later = setTimeout(flush, wait);
      return;
    }
    const seq = s.want;
    s.sending = true;
    s.sentAt = Date.now();
    client.chatRead(conv, seq, root, requireAccount()).then((next) => {
      const latest = currentRow();
      if (!latest) return;
      // A thread's marker leaves the conversation's own mark as it was.
      if (root) s.sent = Math.max(s.sent, seq);
      else {
        const read_seq = Math.max(next.read_seq ?? seq, seq);
        if (read_seq > (latest.read_seq ?? 0)) {
          const mentions = latest.mentions !== current.mentions && (latest.head ?? 0) > read_seq ? latest.mentions : next.mentions;
          store.dispatch({ type: "chat_read", conv, read_seq, mentions: mentions ?? 0 });
        }
      }
    }, () => {
      // Not taken now: the next look at the end asks again.
    }).finally(() => {
      s.sending = false;
      if (s.want > seq) flush();
    });
  };

  useEffect(() => {
    const s = state.current;
    const back = () => flush();
    window.addEventListener("focus", back);
    document.addEventListener("visibilitychange", back);
    return () => {
      window.removeEventListener("focus", back);
      document.removeEventListener("visibilitychange", back);
      clearTimeout(s.later);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [conv, root]);

  return (seq: number | null) => {
    const s = state.current;
    if (seq === null) {
      s.want = 0;
      return;
    }
    // The same end can still be unread after a failed PUT. flush checks acknowledgements and in-flight work.
    if (seq < s.want) return;
    s.want = seq;
    if (!s.later) flush();
  };
}

/* The most people one picker read returns (the server's CHAT_PEOPLE_MAX). */
const PICKER_MAX = 50;

/* The mention picker's rows for a conversation (c2, UC-20, UC-22): its members, and people in the
   organization outside it (a channel only: a direct conversation's members are fixed). Read once a
   conversation opens; until then the picker stays closed. */
export function useMentionPeople(client: DaemonClient, row: ChatConvDTO): MentionScope | undefined {
  const [scope, setScope] = useState<{ conv: string; scope: MentionScope } | null>(null);
  const conv = row.conv;
  const channel = row.type === "channel";
  const title = channel ? convTitle(row) : undefined;
  const currentAccount = useDirectoryAccount(conv);
  const me = useAppState((s) => s.chat.me?.sub);
  const brindle = useChatFeature("brindle");
  /* A member added or removed is an event in the channel's log: the daemon drops its kept directory as it
     applies it, so the list (and the @here count) is read again when the log moves and once applied. */
  const { head, behind } = row;
  useEffect(() => {
    let live = true;
    Promise.resolve().then(() => {
      const account = currentAccount();
      return live && account ? client.chatPeople("", conv, account) : null;
    }).then((got) => {
      if (!live || !got || !currentAccount()) return;
      // @brindle is offered in channels only, and only by a server that has it.
      const rows = (got.people ?? []).filter((p) => (p.kind ?? "person") === "person" && p.sub && p.handle && (!p.ai || (channel && brindle)));
      // Who @here reaches: everyone here but the sender. A list the server cut short can't say.
      const reached = channel && (got.people ?? []).length < PICKER_MAX
        ? rows.filter((p) => p.member !== false && !p.ai && p.sub !== me).length : undefined;
      setScope({ conv, scope: { repliesReach: false, here: channel, channel: title, askElsewhere: !channel && brindle,
        notified: reached,
        people: rows.filter((p) => p.member !== false || channel)
          .map((p) => ({ key: p.sub!, name: p.handle!, full: p.name && p.name !== p.handle ? p.name : undefined, ai: p.ai,
            self: p.sub === me, group: p.member === false ? "outside" as const : "member" as const })) } });
    }, () => {
      // The picker stays closed; a typed @handle still goes as text.
    });
    return () => { live = false; };
  }, [client, conv, channel, title, currentAccount, me, brindle, head, behind]);
  return scope?.conv === conv ? scope.scope : undefined;
}
