import { useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { ChatConvDTO, ChatMemberDTO, ChatState } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import type { AppStore } from "../../store/store";
import { useAppState, useStore } from "../../store/useStore";

const changes = new EventTarget();
const MAX_READS = 4;

export function directMembersChanged(store: AppStore, conv: string): void {
  changes.dispatchEvent(new CustomEvent("members", { detail: { store, conv } }));
}

interface Roster {
  version: ChatConvDTO["version"];
  rejoin: number | undefined;
  people?: ChatMemberDTO[];
}

const sameRoster = (roster: Roster | undefined, row: ChatConvDTO, rejoins: ChatState["rejoins"]) =>
  roster && roster.version === row.version && roster.rejoin === rejoins.get(row.conv);

/* Conversation summaries have no roster. Read it once per version for each DM (groups are DMs too).
   Keep completed and failed reads scoped to the signed-in account. */
export function useSidebarPeople(client: DaemonClient | null) {
  const store = useStore();
  const [snapshot, setSnapshot] = useState<{ account: ChatAccount; rosters: Map<string, Roster> }>();
  const ready = useAppState((s) => !!snapshot && s.chat.link === "live" && chatAccountFresh(s.chat, snapshot.account));
  const rejoins = useAppState((s) => s.chat.rejoins);

  useEffect(() => {
    if (!client) return;
    let live = true;
    let account: ChatAccount | null = null;
    const rosters = new Map<string, Roster>();
    const pending = new Set<string>();
    const publish = () => { if (account) setSnapshot({ account, rosters: new Map(rosters) }); };
    const pump = () => {
      if (!live) return;
      const chat = store.getState().chat;
      if (!account || !chatAccountFresh(chat, account)) {
        if (account) setSnapshot(undefined);
        account = verifiedChatAccount(chat);
        rosters.clear();
      }
      const actor = account;
      if (!actor || chat.link !== "live" || pending.size >= MAX_READS) return;
      for (const conv of chat.order) {
        if (pending.size >= MAX_READS) break;
        const row = chat.convs[conv];
        if (row?.type !== "dm" || pending.has(conv) || sameRoster(rosters.get(conv), row, chat.rejoins)) continue;
        const roster: Roster = { version: row.version, rejoin: chat.rejoins.get(conv) };
        rosters.set(conv, roster);
        pending.add(conv);
        void client.chatMembers(conv, actor).then(({ members }) => {
          const now = store.getState().chat;
          const current = now.convs[conv];
          if (!live || !chatAccountFresh(now, actor) || current?.type !== "dm" ||
              rosters.get(conv) !== roster || !sameRoster(roster, current, now.rejoins)) return;
          const people = members.filter((m) => m.sub && m.sub !== actor.sub && m.member !== false && !m.ai && (m.kind ?? "person") === "person");
          rosters.set(conv, { ...roster, people });
          publish();
        }, () => undefined).finally(() => {
          pending.delete(conv);
          pump();
        });
      }
    };
    const invalidate = (event: Event) => {
      const change = (event as CustomEvent<{ store: AppStore; conv: string }>).detail;
      if (change.store !== store || !rosters.delete(change.conv)) return;
      publish();
      pump();
    };
    changes.addEventListener("members", invalidate);
    const unsubscribe = store.subscribe(pump);
    // A discarded mount should never start a read.
    void Promise.resolve().then(pump);
    return () => {
      live = false;
      changes.removeEventListener("members", invalidate);
      unsubscribe();
    };
  }, [client, store]);

  return (row: ChatConvDTO) => {
    const roster = ready ? snapshot?.rosters.get(row.conv) : undefined;
    return roster && sameRoster(roster, row, rejoins) ? roster.people : undefined;
  };
}
