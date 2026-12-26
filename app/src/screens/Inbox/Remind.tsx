/* Remind, on a "Sent to teammates" row: a direct message to someone the item waits on, written on the row
   with the item's Library link, and sent through Team chat's own send and outbox. One a day for each item and
   person, remembered per organization and account. The reminder is bound to the row it was opened from. */

import { useEffect, useState, type ReactNode } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import type { InboxItemDTO, PersonDTO } from "../../api/schema";
import { quiet } from "../../components/ui";
import { chatWindow } from "../../store/chat";
import { chatAccountFresh, chatCreationFresh, chatServed, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { postChat } from "../Chat/Pending";
import { Composer, useDraftLink, useDraftText, type ComposerSend } from "../Session/Chat/Composer";
import { readSaved, save, storageKey } from "./inboxDrafts";
import { isWaitingApproval } from "./items";
import type { ShelfItem } from "./ShelfDetail";

/* What the shelf needs to offer Remind and show the box. */
export interface ShelfRemind {
  /* Who Remind would message about this row, and when they were last reminded today. Undefined: not offered. */
  offer(item: ShelfItem): { name: string; sentAt?: number } | undefined;
  writing?: ShelfItem;
  start(item: ShelfItem): void;
  cancel(): void;
  box(): ReactNode;
}

interface Writing {
  item: ShelfItem;
  person: PersonDTO;
  account: ChatAccount;
  generation: number;
  session: string | null;
}

interface Sent { at: number; conv: string; client_id: string }

export const firstName = (name?: string | null) => name?.trim().split(/\s+/)[0] || "teammate";
const fullName = (person: PersonDTO) => person.name?.trim() || "your teammate";

const sentKey = (account: ChatAccount, item: ShelfItem, person: PersonDTO) =>
  storageKey({ owner: account.sub, item: JSON.stringify(["remind", account.org, item.waiting_approval.plan, person.sub]) });

const sentToday = (key: string) => {
  const sent = readSaved<Sent>(key);
  return sent && new Date(sent.at).toDateString() === new Date().toDateString() ? sent : undefined;
};

/* The same wait, still on this person. */
const stillWaiting = (inbox: readonly InboxItemDTO[], { item, person }: Writing) => inbox.some((now) =>
  isWaitingApproval(now) && !!now.waiting_approval && now.item_key === item.item_key
  && now.waiting_approval.plan === item.waiting_approval.plan && now.waiting_approval.version === item.waiting_approval.version
  && now.waiting_approval.waiting_on.some(({ sub }) => sub === person.sub));

export function useRemind(client: DaemonClient, session: string | null) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const inbox = useAppState((s) => s.inbox);
  const generation = useAppState((s) => s.chatAccount.generation);
  const [writing, setWriting] = useState<Writing>();
  const [notice, setNotice] = useState<{ text: string; stopped?: boolean }>({ text: "" });
  const account = verifiedChatAccount(chat);

  // Another account, or another session's Inbox: the box goes with what it was opened on.
  if (writing && (!chatAccountFresh(chat, writing.account) || writing.generation !== generation)) {
    setWriting(undefined);
    setNotice({ text: "Your account changed, so the reminder wasn't sent.", stopped: true });
  } else if (writing && writing.session !== session) setWriting(undefined);

  // The person the row is waiting on: the first in its order (the row's avatar) who can be messaged.
  const remindee = (item: ShelfItem) => account && chatServed(chat) && item.doc
    ? item.waiting_approval.waiting_on.find(({ sub }) => sub && sub !== account.sub) : undefined;

  async function send(to: Writing, key: string, linked: string | undefined, message: ComposerSend) {
    const check = () => {
      if (!chatAccountFresh(store.getState().chat, to.account) || store.getState().chatAccount.generation !== to.generation) {
        throw new Error("Your account changed, so nothing was sent.");
      }
      if (!stillWaiting(store.getState().inbox, to)) throw new Error(`${fullName(to.person)} is no longer waiting on this.`);
    };
    check();
    const record = sentKey(to.account, to.item, to.person);
    if (sentToday(record)) throw new Error(`You already reminded ${fullName(to.person)} today.`);
    const { rejoins } = store.getState().chat;
    const made = await client.chatCreate({ type: "dm", members: [{ kind: "person", id: to.person.sub }] }, to.account);
    check();
    const current = store.getState().chat;
    if (!chatCreationFresh(current, rejoins, made.conv)) throw new Error("That conversation changed. Try again.");
    store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...current.convs[made.conv] } });
    const { client_id, state } = await postChat(store, client,
      { conv: made.conv, account: to.account, membership: rejoins.get(made.conv), draft: key, library: () => linked ?? null }, message);
    if (state === "refused") throw new Error("The server refused it.");
    save(record, { at: Date.now(), conv: made.conv, client_id } satisfies Sent);
    setWriting((now) => now === to ? undefined : now);
    setNotice({ text: `Reminder sent to ${fullName(to.person)}` });
  }

  const gone = writing && !stillWaiting(inbox, writing);
  const shelf: ShelfRemind = {
    offer(item) {
      const person = remindee(item);
      if (!person || !account) return;
      const sent = sentToday(sentKey(account, item, person));
      // A message the server has since refused was not a reminder.
      const refused = sent && chatWindow(chat, sent.conv)?.pending.some((p) => p.client_id === sent.client_id && p.state === "refused");
      return { name: firstName(person.name), sentAt: sent && !refused ? sent.at : undefined };
    },
    writing: writing?.item,
    start(item) {
      const person = remindee(item);
      if (!person || !account) return;
      setNotice({ text: "" });
      setWriting({ item, person, account, generation, session });
    },
    cancel: () => setWriting(undefined),
    box: () => writing && <RemindBox key={JSON.stringify([writing.account, writing.item.waiting_approval.plan, writing.person.sub])}
      writing={writing} gone={!!gone} onSend={send} onCancel={() => setWriting(undefined)} />,
  };
  return { shelf, notice };
}

function RemindBox({ writing: to, gone, onSend, onCancel }: {
  writing: Writing; gone: boolean; onCancel(): void;
  onSend(to: Writing, key: string, linked: string | undefined, message: ComposerSend): Promise<void>;
}) {
  const { item, person, account } = to;
  const key = `remind:${JSON.stringify([account.org, account.sub, item.waiting_approval.plan, person.sub])}`;
  const [text, setText] = useDraftText(key);
  const [linked, setLinked] = useDraftLink(key);
  // A new note starts with the item linked; a kept one stays as it was left.
  useEffect(() => {
    if (!text && !linked && item.doc) setLinked({ id: item.doc, title: item.detail ?? "" } as AnalysisDoc);
  }, []);
  const name = fullName(person);
  return (
    <div className="inbox-shelf-write" onKeyDown={(event) => {
      if (event.key !== "Escape") return;
      event.stopPropagation();
      onCancel();
    }}>
      <Composer compact="message" attach={false} autoFocus draftKey={key} value={text} onText={setText} disabled={gone}
        placeholder={`Message ${firstName(person.name)}`} label={`Reminder to ${name}`}
        onSend={(message) => onSend(to, key, linked?.id, message)}
        notice={gone
          ? <p role="alert" className="text-xs text-sap">{name} is no longer waiting on this, so nothing was sent.</p>
          : <p className="text-xs text-ink-3">Direct message to {name}</p>}
        actions={<button type="button" className={`${quiet} h-6 px-[9px] text-xs`} onClick={onCancel}>Cancel</button>} />
    </div>
  );
}
