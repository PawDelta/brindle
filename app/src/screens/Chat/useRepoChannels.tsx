/* Which channels hold this machine's checkouts (UC-70): each one's chat address, asked while chat is on and
   again when the projects change, and whether a channel links it. The company channel's links don't count
   (chat_cache.linked_channels). */

import { useContext, useEffect, useState } from "react";
import type { DaemonClient } from "../../api/client";
import type { ChatConvDTO, ChatRepoDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { SessionsContext } from "../../store/sessions";
import { useAppState, useStore } from "../../store/useStore";

const NONE: Record<string, string> = {};

export interface RepoChannels {
  addresses: Record<string, string>;
  /* "none" only once it is known: chat on and the checkout's address read. null otherwise. */
  linkOf(repo: string): "linked" | "none" | null;
  /* Whether the checkout's address has been read, so `addresses` speaks for it. */
  knows(repo: string): boolean;
}

/* Whether none of the sessions on this machine is in a repository the channel links: false until that is
   known. The company channel's links don't count. */
export function useNoSessionsHere(client: DaemonClient, conv: ChatConvDTO): boolean {
  const feed = useContext(SessionsContext);
  const links = conv.type === "channel" && !conv.company ? conv.links ?? [] : [];
  const busy = feed?.repos?.filter((r) => !r.demo && feed.sessions[r.repo_root]?.length).map((r) => r.repo_root);
  const repos = useRepoChannels(links.length && busy ? client : null, busy ?? []);
  return !!links.length && !!busy && busy.every((root) => repos.knows(root)
    && !links.some((l) => l.repo_root === root || l.address === repos.addresses[root]));
}

export function useRepoChannels(client: DaemonClient | null, roots: readonly string[]): RepoChannels {
  const store = useStore();
  const account = useAppState((s) => {
    const a = verifiedChatAccount(s.chat);
    return a ? JSON.stringify(a) : "";
  });
  const unavailable = useAppState((s) => s.chat.link === "unavailable");
  const convs = useAppState((s) => s.chat.convs);
  const listed = roots.join("\n");
  // An answer for an earlier list stays shown until the next one arrives; it says nothing of a new checkout,
  // nor of one whose address couldn't be read (left out of the answer). `roots` are those it does speak of.
  const [read, setRead] = useState<{ account: string; roots: string[]; addresses: Record<string, string> } | null>(null);
  useEffect(() => {
    if (!client || !account) return;
    const who = JSON.parse(account) as ChatAccount;
    let current = true;
    const keep = (repos: ChatRepoDTO[] | null) => {
      if (!current || !chatAccountFresh(store.getState().chat, who)) return;
      setRead(repos && { account, roots: repos.map((r) => r.repo_root),
        addresses: Object.fromEntries(repos.flatMap((r) => (r.address ? [[r.repo_root, r.address]] : []))) });
    };
    client.chatRepos(who).then((got) => keep(got.repos), () => keep(null));
    return () => { current = false; };
  }, [client, account, listed, store]);
  const mine = read && read.account === account ? read : null;
  const linked = new Set(Object.values(convs)
    .filter((c) => c.type === "channel" && !c.company && !c.ended_at && c.state !== "archived")
    .flatMap((c) => (c.links ?? []).flatMap((l) => [l.address, l.repo_root])));
  const addresses = mine?.addresses ?? NONE;
  return {
    addresses,
    linkOf: (repo) => linked.has(repo) || (!!addresses[repo] && linked.has(addresses[repo])) ? "linked"
      : mine && !unavailable && mine.roots.includes(repo) ? "none" : null,
    knows: (repo) => !!mine?.roots.includes(repo),
  };
}

export function NoChannelTag() {
  return (
    <span className="shrink-0 whitespace-nowrap rounded-sm border border-line px-1 text-[10.5px] font-normal text-ink-3" data-testid="no-channel"
      title="Its repository is not linked to any channel">no channel</span>
  );
}
