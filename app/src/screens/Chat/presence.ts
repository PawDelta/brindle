/* Presence (the bootstrap's feature `presence`): the app says when the person is using brindle, and the
   screens that show a conversation's members read them again while open. Without Team chat or the feature
   nothing here listens or asks. */

import { useEffect, useRef } from "react";
import type { DaemonClient } from "../../api/client";
import { inFront } from "../../lib/inFront";
import type { ChatMemberDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { useChatFeature } from "./people";

export const PRESENCE_REPORT_MS = 30_000;
export const PRESENCE_READ_MS = 60_000;

const USE = ["keydown", "pointerdown", "wheel"] as const;

/* Keys, presses and the wheel while the window is in front, told to the daemon at most once every
   PRESENCE_REPORT_MS. A report that fails is dropped: the next use says it again. */
export function usePresenceReport(client: DaemonClient | null): void {
  const org = useAppState((s) => (s.chat.features.includes("presence") ? verifiedChatAccount(s.chat)?.org : undefined));
  const sub = useAppState((s) => verifiedChatAccount(s.chat)?.sub);
  useEffect(() => {
    if (!client || !org || !sub) return;
    let sent = -Infinity;
    const used = () => {
      const now = Date.now();
      if (now - sent < PRESENCE_REPORT_MS || !inFront()) return;
      sent = now;
      client.chatPresence({ org, sub }).catch(() => undefined);
    };
    // Capture: a terminal or a menu that stops an event's propagation was still used.
    const options = { capture: true, passive: true };
    for (const kind of USE) window.addEventListener(kind, used, options);
    return () => { for (const kind of USE) window.removeEventListener(kind, used, options); };
  }, [client, org, sub]);
}

/* A conversation's members, read again every PRESENCE_READ_MS while the screen showing them is open (and
   at once with `atOnce`). `version` counts the rosters applied: an answer asked under an older one, or for
   an account no longer signed in, is dropped. A failed read leaves what is shown. */
export function useMemberReads(client: DaemonClient, conv: string | undefined, account: ChatAccount | null,
  version: { current: number }, apply: (members: ChatMemberDTO[]) => void, atOnce = false): void {
  const store = useStore();
  const shown = useChatFeature("presence");
  const latest = useRef(apply);
  latest.current = apply;
  useEffect(() => {
    if (!shown || !conv || !account) return;
    let live = true;
    const read = () => {
      if (!chatAccountFresh(store.getState().chat, account)) return;
      const asked = version.current;
      client.chatMembers(conv, account).then((got) => {
        if (!live || asked !== version.current || !chatAccountFresh(store.getState().chat, account)) return;
        version.current++;
        latest.current(got.members);
      }, () => undefined);
    };
    if (atOnce) read();
    const timer = setInterval(read, PRESENCE_READ_MS);
    return () => { live = false; clearInterval(timer); };
  }, [account, atOnce, client, conv, shown, store, version]);
}
