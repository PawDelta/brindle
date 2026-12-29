import { useContext, useEffect, useState, useSyncExternalStore } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonContext } from "../../api/context";
import { initialChat, type ChatState } from "../../store/chat";
import { chatServed, verifiedChatAccount } from "../../store/chatAccount";
import { StoreContext } from "../../store/useStore";

const noSubscription = () => () => undefined;

export function teamPhotoServed(chat: ChatState): boolean {
  return chatServed(chat) && chat.me?.photo !== undefined;
}

export function usePhotoChat() {
  const app = useContext(StoreContext);
  return useSyncExternalStore(app?.subscribe ?? noSubscription, () => app?.getState().chat ?? initialChat);
}

/* Share the daemon read across avatars for a person. Reconnect and profile events
   start a fresh set of reads, and the daemon reuses the bytes if the version agrees. */
const reads = new WeakMap<DaemonClient, { revision: string; photos: Map<string, Promise<string | null>> }>();

export function useTeamPhoto(person?: string, you = false): string | null {
  const client = useContext(DaemonContext);
  const app = useContext(StoreContext);
  const revision = useSyncExternalStore(app?.subscribe ?? noSubscription, () => {
    const chat = app?.getState().chat;
    if (!chat || !teamPhotoServed(chat) || !chat.org || !chat.me?.sub) return null;
    if (!person && !you) return null;
    return JSON.stringify([chat.org, chat.me.sub, chat.gen, chat.avatarRevision]);
  });
  const account = revision && app ? verifiedChatAccount(app.getState().chat) : null;
  const { org, sub, gen } = account ?? {};
  const target = person || (you ? sub : undefined);
  const identity = target && org && sub ? JSON.stringify([org, sub, gen, target]) : null;
  const [shown, setShown] = useState<{ client: DaemonClient; identity: string; photo: string | null }>();

  useEffect(() => {
    if (!client || (!person && !you)) return;
    if (!revision) reads.delete(client);
    if (!revision || !identity || !org || !sub || !target || !client.chatPersonPhoto) return;
    let cache = reads.get(client);
    if (cache?.revision !== revision) {
      cache = { revision, photos: new Map() };
      reads.set(client, cache);
    }
    let read = cache.photos.get(target);
    if (!read) {
      read = client.chatPersonPhoto(target, { org, sub }).then(({ photo }) => photo);
      cache.photos.set(target, read);
      if (cache.photos.size > 64) cache.photos.delete(cache.photos.keys().next().value!);
    }
    let current = true;
    void read.then((photo) => { if (current) setShown({ client, identity, photo }); }, () => {
      const latest = reads.get(client);
      if (latest?.revision === revision && latest.photos.get(target) === read) latest.photos.delete(target);
    });
    return () => { current = false; };
  }, [client, identity, org, sub, target, revision, person, you]);

  return shown && shown.client === client && shown.identity === identity ? shown.photo : null;
}
