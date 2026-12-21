/* A channel or direct conversation: header, messages, composer and the thread panel
   (Team chat card c1; docs/design/team-chat/spec.md, section 5.8; UC-10, UC-13, UC-15, UC-35).
   Its messages come from the daemon's cache and update by event (useChat.ts): a message that arrives
   shows without a reload, once. A thread opens in the rail beside it (or under it, in a narrow window). */

import { useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import type { Route } from "../../routes";
import { quiet } from "../../components/ui";
import { chatDraftKey, type ChatConvDTO, type ChatHitDTO, type ChatNotice } from "../../store/chat";
import { saveLastConv } from "../../store/storage";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { Composer, useDraftText, type ComposerSend } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { useRailWidth } from "../Session/Visuals/ReviewRail";
import { ActiveWorkPanel, sessionHandle } from "./ActiveWork";
import { ActiveWorkToggle, ChannelHeader, MuteToggle, convTitle } from "./ChannelHeader";
import { ConflictNote, conflictOf } from "./conflict";
import { LibraryLink } from "./LibraryLink";   // l2
import { Members } from "./Members";
import { MessageList, type Chosen } from "./MessageList";
import { MessageRow } from "./MessageRow";
import { PendingRow, useChatSend } from "./Pending";
import { ChatPeopleProvider } from "./people";
import { ReplyBox } from "./ReplyBox";
import { SearchBar } from "./SearchBar";
import { ThreadPanel } from "./ThreadPanel";
import { ChatScope, useChatWindow } from "./useChat";

export interface ChannelViewProps {
  client: DaemonClient;
  conv: string;
  thread?: number;
  at?: number;
  /* r2 (UC-51): a session whose row Active work opens on (a Building card's builder). */
  work?: string;
  navigate(route: Route): void;
}

export function ChannelView(props: ChannelViewProps): ReactElement {
  return <ChatScope client={props.client}><Channel key={props.conv} {...props} /></ChatScope>;
}

function Channel({ client, conv, thread, at, work, navigate }: ChannelViewProps): ReactElement {
  const row = useAppState((s) => s.chat.convs[conv]);
  const chat = useAppState((s) => s.chat.on);
  const whyOff = useAppState((s) => s.chat.whyOff);
  // Another person or organization signing in directly gets a fresh view: its windows were dropped by the store.
  const account = useAppState((s) => `${s.chat.gen}:${chatDraftKey(s.chat, "")}`);
  const { setHost, folded } = useRailWidth();

  if (!row) {
    const state = chat ? "missing" : whyOff ? "off" : "loading";
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-8 text-[13.5px] text-ink-3" data-testid="channel-view" data-state={state} role="status">
        {state === "missing" ? "This conversation isn't one you can open." : state === "off" ? "Team chat is off." : "Opening…"}
      </div>
    );
  }
  return (
    <div ref={setHost} className={`flex min-h-0 min-w-0 flex-1 ${folded ? "flex-col" : "flex-row"}`} data-testid="channel-view" data-state="open">
      <Open key={account} client={client} row={row} thread={thread} at={at} work={work} navigate={navigate} folded={folded} />
    </div>
  );
}

// Store changes can precede React's cleanup. Check both the originating account and the mounted view.
function useCurrentConversation(conv: string) {
  const store = useStore();
  const gen = useAppState((s) => s.chat.gen);
  const account = useAppState((s) => chatDraftKey(s.chat, conv));
  const live = useRef(true);
  useLayoutEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  return () => {
    const chat = store.getState().chat;
    return live.current && chat.gen === gen && chatDraftKey(chat, conv) === account ? chat.convs[conv] : undefined;
  };
}

function Open({ client, row, thread, at, work, navigate, folded }: { client: DaemonClient; row: ChatConvDTO; thread?: number; at?: number; work?: string; navigate(route: Route): void; folded: boolean }) {
  const store = useStore();
  const conv = row.conv;
  const current = useCurrentConversation(conv);
  const me = useAppState((s) => s.chat.me?.sub ?? "");
  const hold = useChatWindow(client, conv);
  const w = hold.window;
  const draftKey = useAppState((s) => chatDraftKey(s.chat, conv));
  const [text, setText] = useDraftText(draftKey);
  const [linked, setLinked] = useState<AnalysisDoc | null>(null);   // l2: the Library document the next message links
  const post = useChatSend(client, conv, undefined, () => linked?.id ?? null);
  const send = async (s: ComposerSend) => {
    await post(s);
    // A link picked while posting belongs to the next message.
    if (current()) setLinked((selection) => selection === linked ? null : selection);
  };
  const [members, setMembers] = useState(false);
  const [searching, setSearching] = useState(false);
  const [working, setWorking] = useState(!!work);   // s3: Active work open beside the messages
  // r2: a builder's link opens Active work on its session's row, also on a channel already open.
  const [seenWork, setSeenWork] = useState(work);
  if (work !== seenWork) {
    setSeenWork(work);
    if (work) setWorking(true);
  }
  // The Library board opened from the sidebar shows this channel's order (UC-46): the last channel opened.
  useEffect(() => {
    if (row.type === "channel") saveLastConv(conv);
  }, [conv, row.type]);
  const [conflict, setConflict] = useState<{ was: ChatConvDTO; now: ChatConvDTO } | null>(null);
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
  useEffect(() => {
    if (target && loaded) void through(target.seq);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [target, loaded, conv]);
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
  const rename = async (name: string) => {
    setConflict(null);
    try {
      const next = await client.chatPatch(conv, { name, ...(row.version != null ? { if_version: row.version } : {}) });
      applyRename(next);
    } catch (e) {
      const now = conflictOf(e);
      if (now && applyRename(now)) setConflict({ was: row, now });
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
    const next = await client.chatPrefs(conv, { muted });
    const latest = current();
    if (latest && next.muted != null) store.dispatch({ type: "chat_conv", conv, row: { ...latest, muted: next.muted } });
  };
  // A notice's Add (UC-22): the person (or the session's owner) joins and is told of that message.
  const actor = verifiedChatAccount(useAppState((s) => s.chat));
  const addFromNotice = (seq: number) => (n: ChatNotice) => {
    const sub = n.type === "owner_not_member" ? n.owner?.sub : n.sub;
    if (!sub) return Promise.reject(new Error("Nobody to add."));
    if (!actor || !current() || !chatAccountFresh(store.getState().chat, actor)) {
      return Promise.reject(new Error("The Team chat account changed."));
    }
    return client.chatAddMembers(conv, [{ kind: "person", id: sub }], seq, actor);
  };

  return (
    <ChatPeopleProvider client={client} conv={conv} channel={row.type === "channel" ? title : undefined}>
      <section className="flex min-h-0 min-w-0 flex-1 flex-col" aria-label={row.type === "channel" ? `#${title}` : title}>
        <ChannelHeader conv={row} onMembers={() => setMembers(true)} onSearch={() => setSearching((now) => !now)}
          onRename={row.type === "channel" ? rename : undefined}
          slots={<>
            <MuteToggle conv={row} onMute={mute} />
            {row.type === "channel" && <ActiveWorkToggle open={working} onToggle={() => setWorking((now) => !now)} />}
            {/* UC-45: the channel's board, in this channel's order. */}
            {row.type === "channel" && <button type="button" className={quiet} data-testid="channel-library" onClick={() => navigate({ screen: "knowledge", view: "docs", conv })}>Library</button>}
          </>}
          note={conflict && <div className="mt-1"><ConflictNote was={conflict.was} now={conflict.now} /></div>} />
        {searching && <SearchBar client={client} conv={conv} onOpen={openHit} />}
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
          at={target}
          renderRow={(m) => (
            <MessageRow message={m} me={me} client={client} navigate={navigate} onNotice={addFromNotice(m.seq)}
              onReply={() => openThread(m.seq)}
              onEdit={(t) => client.chatEdit(conv, m.seq, t)}
              onDelete={() => client.chatDelete(conv, m.seq)}
              footer={m.replies ? <ReplyBox count={m.replies} last={m.last_reply_at ? { seq: 0, at: m.last_reply_at } : undefined} onOpen={() => openThread(m.seq)} /> : null} />
          )}
          renderPending={(p) => <PendingRow client={client} pending={p} me={me} />}
          empty={w && !w.stale && <p className="px-5 py-6 text-[13px] text-ink-3" data-state="empty">No messages yet. Say hello.</p>}
        />
        <div className="shrink-0 px-4 pb-4">
          <Composer value={text} onText={setText} onSend={send} placeholder={`Message ${row.type === "channel" ? "#" : ""}${title}`}
            draftKey={draftKey} busy={row.state === "archived"} people={people}
            addSlot={<LibraryLink client={client} linked={linked} onLink={setLinked} disabled={row.state === "archived"} />} />
        </div>
      </section>
      {working && row.type === "channel" && <ActiveWorkPanel client={client} conv={conv} navigate={navigate} focus={work} onClose={() => setWorking(false)} />}
      {root !== undefined && <ThreadPanel key={root} client={client} conv={conv} root={root} at={replyAt} onClose={closeThread} folded={folded} navigate={navigate} />}
      {members && <Members client={client} conv={row} onClose={() => setMembers(false)}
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

const inFront = () => typeof document === "undefined"
  || (document.visibilityState !== "hidden" && (typeof document.hasFocus !== "function" || document.hasFocus()));

/* The read marker (c2, UC-60): the conversation open, in front and scrolled to its end moves it to the
   newest message shown, never back, at most once a second; the daemon updates its cache at once and its
   outbox sends it on, so the mark clears on every machine. Shown while the app is behind another window,
   it waits until the app is in front again. With `root`, it is that thread's marker (the replies' own
   numbering), which the conversation's row does not hold: what was sent is kept here. */
export function useReadMarker(client: DaemonClient, row: Pick<ChatConvDTO, "conv">, root?: number): (seq: number) => void {
  const store = useStore();
  const conv = row.conv;
  const currentRow = useCurrentConversation(conv);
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
    client.chatRead(conv, seq, root).then((next) => {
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

  return (seq: number) => {
    const s = state.current;
    if (seq <= s.want) return;
    s.want = seq;
    if (!s.later) flush();
  };
}

/* The mention picker's rows for a conversation (c2, UC-20, UC-22): its members, and people in the
   organization outside it (a channel only: a direct conversation's members are fixed). Read once a
   conversation opens; until then the picker stays closed. */
export function useMentionPeople(client: DaemonClient, row: ChatConvDTO): MentionScope | undefined {
  const [scope, setScope] = useState<{ conv: string; scope: MentionScope } | null>(null);
  const conv = row.conv;
  const channel = row.type === "channel";
  useEffect(() => {
    let live = true;
    Promise.resolve().then(() => client.chatPeople("", conv)).then(({ people }) => {
      if (!live) return;
      const rows = (people ?? []).filter((p) => p.kind !== "team" && p.kind !== "session" && p.sub && p.handle);
      // s3 (UC-20, UC-21): the supervisor sessions Active work would show here. The daemon's session row
      // carries the session id as `sub` and the owner's handle; the owner's account comes from their row.
      const subs = new Map(rows.map((p) => [p.handle!, p.sub!]));
      const sessions = (people ?? []).filter((p) => p.kind === "session" && p.sub && p.tag && subs.has(p.owner ?? p.handle ?? ""))
        .map((p) => {
          const owner = p.owner ?? p.handle!;
          return { key: p.sub!, name: sessionHandle(owner, p.tag), group: "supervisor" as const,
            session: { sub: subs.get(owner)!, owner, tag: p.tag!, ...(p.goal ? { goal: p.goal } : {}) } };
        });
      setScope({ conv, scope: { repliesReach: false, here: channel,
        people: [...rows.filter((p) => p.member !== false || channel)
          .map((p) => ({ key: p.sub!, name: p.handle!, group: p.member === false ? "outside" as const : "member" as const })), ...sessions] } });
    }, () => {
      // The picker stays closed; a typed @handle still goes as text.
    });
    return () => { live = false; };
  }, [client, conv, channel]);
  return scope?.conv === conv ? scope.scope : undefined;
}
