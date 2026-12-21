import { useContext, useMemo, useSyncExternalStore } from "react";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";

const none = () => () => undefined;
export type LibraryChat = { account: ChatAccount; membership(conv: string): number; fresh(conv?: string): boolean };

/* The Library also runs without Team chat. A pending save may outlive the view,
   so check the store itself even after the subscription has gone away. */
export function useLibraryChat(): LibraryChat | null {
  const store = useContext(StoreContext);
  const chat = useSyncExternalStore(store?.subscribe ?? none, () => store?.getState().chat ?? null);
  const { org, sub, gen } = (chat && verifiedChatAccount(chat)) ?? {};
  const rejoins = chat?.rejoins;
  return useMemo(() => {
    if (!store || !org || !sub || gen == null || !rejoins) return null;
    const account = { org, sub, gen };
    const membership = (conv: string) => rejoins.get(conv) ?? 0;
    // A missing sidebar row alone doesn't establish loss (the list may still be loading).
    const fresh = (conv?: string) => {
      const current = store.getState().chat;
      return chatAccountFresh(current, account) && (!conv || (!current.removed.get(org)?.has(conv)
        && membership(conv) === (current.rejoins.get(conv) ?? 0)));
    };
    return { account, membership, fresh };
  }, [store, org, sub, gen, rejoins]);
}
