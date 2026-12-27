/* Who the people in a conversation are (UC-12, UC-21, UC-71). The daemon answers a message's sender as a
   sub and a device, with no handle or name, so the app names them from the organization's picker rows and
   the conversation's members (which keep former members), read once a conversation opens and again when a
   sender is in neither. A sub is never shown: a sender not yet named is "Someone". */

import { createContext, useCallback, useContext, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import { shared } from "../../api/libraryReads";
import type { ChatBy, ChatPostDTO, ChatPrincipalDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useLibraryDocChanges } from "../../store/libraryReader";
import type { AppStore } from "../../store/store";
import { StoreContext, useAppState, useStore } from "../../store/useStore";

const noSubscribe = () => () => undefined;

/* Whether the server supports a feature ("l1", "brindle", "presence"); false outside the app's store. */
export function useChatFeature(feature: "l1" | "brindle" | "presence"): boolean {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store?.subscribe ?? noSubscribe, () => !!store && store.getState().chat.features.includes(feature));
}

/* A person's presence, "active" or "away"; nothing from a server that doesn't say. */
export function PresenceDot({ presence }: { presence?: "active" | "away" | null }) {
  const shown = useChatFeature("presence");
  if (!shown || !presence) return null;
  const label = presence === "active" ? "Active" : "Away";
  return (
    <span className={`inline-block h-2 w-2 shrink-0 rounded-full ${presence === "active" ? "bg-pass" : "bg-line"}`}
      role="img" aria-label={label} title={label} data-presence={presence} />
  );
}

/* What marks everything @brindle writes, and its rows in the picker and Members. */
export function AiBadge() {
  return (
    <span className="rounded border border-line bg-surface-2 px-1 font-mono text-[10.5px] text-ink-2" data-testid="ai-badge"
      title="An AI agent: brindle wrote this, not a person">AI · brindle</span>
  );
}

/* How an earlier message addressed a session: its owner's handle and its tag ("maya.cache"). Nothing sends
   these any more; a "passed to" line on an old message still names the session so. */
export function sessionHandle(owner: string, tag?: string | null, session?: string): string {
  const t = tag || session || "";
  if (t.includes(".") || !owner) return t;
  return `${owner}.${t}`;
}

export interface ChatPeople {
  conv: string;
  /* The channel's name, when the conversation is one. */
  channel?: string;
  rows: ReadonlyMap<string, ChatPrincipalDTO>;
  /* How many reads have answered. */
  reads: number;
  memberCount?: number;
  memberKey?: string;
  /* A sender none of the rows name: read them again, once for each. */
  missing(sub: string): void;
}

const People = createContext<ChatPeople | null>(null);

export const useChatPeople = () => useContext(People);

export const countMembers = (roster: ChatPrincipalDTO[]) => roster.filter((p) => p.member !== false && !p.ai).length;
export const memberCountLabel = (count: number) => `${count} ${count === 1 ? "member" : "members"}`;

// Open remounts on account or generation changes. Keep its rendered identity even if
// the store switches before an effect starts or a directory answer arrives.
export function useDirectoryAccount(conv?: string) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const [account] = useState(() => verifiedChatAccount(chat));
  const [membership] = useState(() => conv === undefined ? undefined : chat.rejoins.get(conv));
  return useCallback(() => {
    const now = store.getState().chat;
    return account && chatAccountFresh(now, account)
      && (conv === undefined || (now.convs[conv] && now.rejoins.get(conv) === membership)) ? account : null;
  }, [account, conv, membership, store]);
}

export function ShareLinkedPlan({ client, conv, doc }: { client: DaemonClient; conv: string; doc: string }) {
  const store = useStore();
  const currentAccount = useDirectoryAccount(conv);
  const archived = useAppState((s) => s.chat.convs[conv]?.state === "archived");
  const membership = useAppState((s) => s.chat.rejoins.get(conv));
  const chatPeople = useChatPeople();
  const memberKey = chatPeople?.memberKey;
  const docChange = useLibraryDocChanges(doc);
  const readMissing = useCallback(async (account: ChatAccount) => {
    const { members } = await client.chatMembers(conv, account, doc);
    return new Set(members.flatMap((m) => m.sub && m.sub !== account.sub && m.member !== false && !m.ai
      && (m.kind ?? "person") === "person" && m.can_open_plan === false ? [m.sub] : []));
  }, [client, conv, doc]);
  const active = useRef<object | null>(null);
  const reads = useRef(0);
  const writing = useRef(false);
  const [missing, setMissing] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [shares, setShares] = useState(0);   // finished shares: each reads who lacks access again
  const [failed, setFailed] = useState(false);
  const [unknown, setUnknown] = useState(true);
  useLayoutEffect(() => {
    active.current = {};
    return () => { active.current = null; };
  }, [client, conv, doc]);
  useEffect(() => {
    const account = currentAccount();
    if (!account || archived) return;
    let live = true;
    const request = ++reads.current;
    const key = JSON.stringify(["plan-members", account, conv, doc, membership, memberKey, docChange, shares]);
    setUnknown(true);
    void shared(client, key, () => client.chatMembers(conv, account, doc)).then(({ members }) => {
      if (live && request === reads.current && !writing.current && currentAccount()) {
        const active = members.filter((m) => m.member !== false && !m.ai && (m.kind ?? "person") === "person");
        const others = active.filter((m) => m.sub && m.sub !== account.sub);
        setUnknown(!active.length || (chatPeople?.memberCount != null && chatPeople.memberCount !== active.length)
          || active.some((m) => !m.sub || m.can_open_plan == null || (m.sub === account.sub && m.can_open_plan === false)));
        setMissing(others.flatMap((m) => m.can_open_plan === false && m.sub ? [m.sub] : []));
      }
    }, () => { if (live && request === reads.current) setUnknown(true); });
    return () => { live = false; };
  }, [client, conv, doc, archived, membership, memberKey, chatPeople?.memberCount, docChange, shares, currentAccount, readMissing]);
  const share = async () => {
    const account = currentAccount();
    if (!account || writing.current || !missing.length) return;
    const view = active.current;
    const current = () => {
      const now = store.getState().chat.convs[conv];
      return currentAccount() && now && now.state !== "archived";
    };
    if (!current()) return;
    writing.current = true;
    setBusy(true);
    setFailed(false);
    try {
      const key = JSON.stringify(["share-chat-plan", account, conv, doc, membership]);
      const result = await shared(client, key, async () => {
        const remaining = new Set(missing);
        let failed = false;
        // This click authorizes the people already shown. The grants can finish after the draft is sent.
        for (const sub of missing) {
          if (!remaining.has(sub)) continue;
          if (!current()) break;
          const roster = await readMissing(account);
          if (!current()) break;
          for (const person of remaining) if (!roster.has(person)) remaining.delete(person);
          if (!remaining.has(sub)) continue;
          try {
            await client.inviteDesignPerson(doc, sub, "view", false, undefined, account);
            remaining.delete(sub);
          } catch {
            failed = true;
          }
        }
        return { remaining: [...remaining], failed };
      });
      if (view === active.current && current()) {
        ++reads.current;
        setMissing(result.remaining);
        setFailed(result.failed);
      }
    } catch {
      if (view === active.current && current()) setFailed(true);
    } finally {
      writing.current = false;
      if (view === active.current && currentAccount()) {
        setBusy(false);
        setShares((n) => n + 1);
      }
    }
  };
  if (archived || (!missing.length && !failed && !unknown)) return null;
  return <div className="text-xs text-ink-2" aria-live="polite" data-testid="linked-doc-access" data-access={unknown ? "unknown" : missing.length ? "missing" : "all"}>
    {!!missing.length && <>
      <span>{missing.length === 1 ? "1 person in this conversation can’t open this document." : `${missing.length} people in this conversation can’t open this document.`}</span>{" "}
      <button type="button" data-action="share-linked-doc" className="underline underline-offset-2" disabled={busy} onClick={() => void share()}>{chatPeople?.channel ? "Share with channel" : "Share with conversation"}</button>
    </>}
    {unknown && <p>Access for this document is unknown.</p>}
    {failed && <p role="alert">Couldn’t give everyone access to the document.</p>}
  </div>;
}

/* The organization's people as `conv` sees them: the sender names and the mention picker ask at the same
   moment, and share one request. A read asked for after the log moved, or after rows may have been lost
   (`swept`), never joins an earlier one. */
export function readPeople(store: AppStore, client: DaemonClient, conv: string, account: ChatAccount) {
  const chat = store.getState().chat;
  const row = chat.convs[conv];
  const key = JSON.stringify(["chat-people", account, conv, chat.rejoins.get(conv), chat.swept, row?.head, row?.behind]);
  return shared(client, key, () => client.chatPeople("", conv, account));
}

export function ChatPeopleProvider({ client, conv, channel, head, behind, children }: {
  client: DaemonClient; conv: string; channel?: string; head?: number; behind?: boolean; children: ReactNode;
}) {
  const store = useStore();
  // Named at once from the last opening's read (ChatState.directory), then read again.
  const [kept] = useState(() => store.getState().chat.directory[conv]);
  const [membership] = useState(() => store.getState().chat.rejoins.get(conv));
  const [read, setRead] = useState<Pick<ChatPeople, "rows" | "reads" | "memberCount" | "memberKey">>(() =>
    ({ ...(kept ?? { rows: new Map() }), reads: 0 }));
  // Rows may have been lost: nothing read before is shown or taken in, and both lists are read again.
  const swept = useAppState((s) => s.chat.swept);
  const [readAt, setReadAt] = useState(swept);
  if (readAt !== swept) {
    setReadAt(swept);
    setRead({ rows: new Map(), reads: 0 });
  }
  const [again, setAgain] = useState(0);
  const asked = useRef(new Set<string>());
  const directory = useRef<Promise<ChatPrincipalDTO[] | undefined> | null>(null);
  const me = useAppState((s) => s.chat.me);
  const currentAccount = useDirectoryAccount(conv);
  useEffect(() => {
    const account = currentAccount();
    // Keep the sender directory for this opening. Only the roster needs refreshing as the log moves.
    directory.current = Promise.resolve().then(async () =>
      account && currentAccount() ? (await readPeople(store, client, conv, account)).people ?? [] : [],
    ).catch(() => undefined);
  }, [store, client, conv, again, currentAccount, swept]);
  useEffect(() => {
    const account = currentAccount();
    if (!account) return;
    let live = true;
    const current = () => live && currentAccount();
    Promise.allSettled([
      directory.current,
      Promise.resolve().then(async () => current() ? (await client.chatMembers(conv, account)).members : undefined),
    ]).then((answers) => {
      const got = answers.flatMap((a) => (a.status === "fulfilled" ? a.value ?? [] : []));
      const roster = answers[1].status === "fulfilled" ? answers[1].value : undefined;
      if (!current() || (!got.length && !roster)) return;
      // Both lists answered: a kept row neither names is not carried on.
      const whole = !!roster && answers[0].status === "fulfilled" && !!answers[0].value;
      setRead((before) => {
        const rows = new Map(whole && before.reads === 0 ? [] : before.rows);
        for (const p of got) {
          if (p.sub && (p.kind ?? "person") === "person") {
            const known = rows.get(p.sub);
            rows.set(p.sub, { ...p, handle: p.handle || known?.handle, name: p.name || known?.name });
          }
        }
        const memberCount = roster ? countMembers(roster) : before.memberCount;
        const memberKey = roster ? JSON.stringify(roster.filter((p) => p.member !== false && !p.ai).map((p) => p.sub).sort()) : before.memberKey;
        return { rows, reads: before.reads + 1, memberCount, memberKey };
      });
    });
    return () => { live = false; };
  }, [client, conv, again, currentAccount, head, behind, swept]);
  useEffect(() => {
    const account = currentAccount();
    if (!account || !read.reads) return;
    const { rows, memberCount, memberKey } = read;
    store.dispatch({ type: "chat_directory", conv, gen: account.gen, swept: readAt, membership, rows, memberCount, memberKey });
  }, [store, conv, membership, read, readAt, currentAccount]);
  const missing = useCallback((sub: string) => {
    if (asked.current.has(sub)) return;
    asked.current.add(sub);
    setAgain((n) => n + 1);
  }, []);
  // What this person wrote is named from their own profile until the people rows answer.
  const value = useMemo(() => {
    const rows = me?.sub && !read.rows.has(me.sub)
      ? new Map(read.rows).set(me.sub, { kind: "person" as const, sub: me.sub, handle: me.handle, name: me.name })
      : read.rows;
    return { ...read, conv, channel, rows, missing };
  }, [conv, channel, read, me, missing]);
  return <People.Provider value={value}>{children}</People.Provider>;
}

/* A sender's row among the conversation's people; none outside a conversation. */
export function usePerson(sub?: string): ChatPrincipalDTO | undefined {
  const people = useChatPeople();
  const known = sub ? people?.rows.get(sub) : undefined;
  const reads = people?.reads ?? 0;
  const missing = people?.missing;
  useEffect(() => {
    if (sub && !known && reads > 0) missing?.(sub);
  }, [sub, known, reads, missing]);
  return known;
}

/* A person's name as the screens say it: their name, else @handle. */
export const personName = (p?: Pick<ChatBy, "name" | "handle">) => p?.name || (p?.handle ? `@${p.handle}` : "");

/* What a sender is called. An earlier message a session posted reads as its owner's ("Maya's session"):
   sessions are not chat users. */
export function byName(m: Pick<ChatPostDTO, "by">, person?: ChatPrincipalDTO): string {
  const by = m.by;
  if (!by) return "Someone";
  if (by.kind === "brindle") return "brindle";
  const own = by.name || person?.name || personName(by) || personName(person);
  if (by.kind === "supervisor") {
    const owner = by.name || person?.name || own;
    return owner ? `${owner}'s session` : "A session";
  }
  return own || (by.kind === "agent" ? "An agent" : "Someone");
}
