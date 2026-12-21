/* Who the people in a conversation are (UC-12, UC-21, UC-71). The daemon answers a message's sender as a
   sub and a device, with no handle or name, so the app names them from the organization's picker rows and
   the conversation's members (which keep former members), read once a conversation opens and again when a
   sender is in neither. A sub is never shown: a sender not yet named is "Someone". */

import { createContext, useCallback, useContext, useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { DaemonClient } from "../../api/client";
import type { ChatBy, ChatPostDTO, ChatPrincipalDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { sessionHandle } from "./ActiveWork";

export interface ChatPeople {
  conv: string;
  /* The channel's name, when the conversation is one. */
  channel?: string;
  rows: ReadonlyMap<string, ChatPrincipalDTO>;
  /* How many reads have answered. */
  reads: number;
  /* A sender none of the rows name: read them again, once for each. */
  missing(sub: string): void;
}

const People = createContext<ChatPeople | null>(null);

export const useChatPeople = () => useContext(People);

// Open remounts on account or generation changes. Keep its rendered identity even if
// the store switches before an effect starts or a directory answer arrives.
export function useDirectoryAccount(conv?: string) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const [account] = useState(() => verifiedChatAccount(chat));
  return useCallback(() => {
    const now = store.getState().chat;
    return account && chatAccountFresh(now, account) && (conv === undefined || now.convs[conv]) ? account : null;
  }, [account, conv, store]);
}

export function ChatPeopleProvider({ client, conv, channel, children }: { client: DaemonClient; conv: string; channel?: string; children: ReactNode }) {
  const [read, setRead] = useState<{ rows: ReadonlyMap<string, ChatPrincipalDTO>; reads: number }>({ rows: new Map(), reads: 0 });
  const [again, setAgain] = useState(0);
  const asked = useRef(new Set<string>());
  const me = useAppState((s) => s.chat.me);
  const currentAccount = useDirectoryAccount(conv);
  useEffect(() => {
    const account = currentAccount();
    if (!account) return;
    let live = true;
    const current = () => live && currentAccount();
    Promise.allSettled([
      Promise.resolve().then(async () => current() ? (await client.chatPeople("", conv, account)).people ?? [] : []),
      Promise.resolve().then(async () => current() ? (await client.chatMembers(conv, account)).members ?? [] : []),
    ]).then((answers) => {
      const got = answers.flatMap((a) => (a.status === "fulfilled" ? a.value : []));
      if (!current() || got.length === 0) return;
      setRead((before) => {
        const rows = new Map(before.rows);
        for (const p of got) {
          if (p.sub && (p.kind ?? "person") === "person") {
            const known = rows.get(p.sub);
            rows.set(p.sub, { ...p, handle: p.handle || known?.handle, name: p.name || known?.name });
          }
        }
        return { rows, reads: before.reads + 1 };
      });
    });
    return () => { live = false; };
  }, [client, conv, again, currentAccount]);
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
    return { conv, channel, rows, reads: read.reads, missing };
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

/* What a sender is called. A supervisor is its session's handle ("maya.cache"), as the mock-up heads its
   messages; until the server names its tag, its owner's supervisor. */
export function byName(m: Pick<ChatPostDTO, "by" | "session">, person?: ChatPrincipalDTO): string {
  const by = m.by;
  if (!by) return "Someone";
  if (by.kind === "brindle") return "brindle";
  const own = personName(by) || personName(person);
  if (by.kind === "supervisor") {
    const tag = m.session?.tag;
    if (tag) return sessionHandle(by.handle || person?.handle || "", tag);
    return own ? `${own}'s supervisor` : "A supervisor";
  }
  return own || (by.kind === "agent" ? "An agent" : "Someone");
}
