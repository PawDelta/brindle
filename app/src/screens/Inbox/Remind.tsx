/* Remind, on a "Sent to teammates" row: a direct message to someone the item waits on, written on the row
   with the item's Library link, and sent through Team chat's own send and outbox. One a day for each item and
   person, remembered per organization and account: the day is used once the message is delivered, and until
   the outbox says so no second one is posted. The reminder is saved with its key before it is posted, so a
   reply lost on the way is settled from the outbox and conversation rather than posted again. The reminder is
   bound to the row it was opened from. */

import { useEffect, useState, type ReactNode } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import type { InboxItemDTO, PersonDTO } from "../../api/schema";
import { quiet } from "../../components/ui";
import { chatAccountFresh, chatCreationFresh, chatServed, verifiedChatAccount, type ChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { newClientId, postChat, refusedBeforeQueue } from "../Chat/Pending";
import { Composer, useDraftLink, useDraftText, type ComposerSend } from "../Session/Chat/Composer";
import { readSaved, save, saveDurably, storageKey } from "./inboxDrafts";
import { isWaitingApproval } from "./items";
import type { ShelfItem } from "./ShelfDetail";

/* What the shelf needs to offer Remind and show the box. */
export interface ShelfRemind {
  /* Who Remind would message about this row, whether a message is still on its way, and when one was delivered
     today. Undefined: not offered. */
  offer(item: ShelfItem): { name: string; sending?: boolean; sentAt?: number } | undefined;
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

/* The last reminder: saved with its key just before it is posted (`posting`), so a reply lost on the way can be
   settled after a restart. `posting` also stands for any later one whose fate is unknown. `at` is when it was saved.
   `text` is kept until it arrives, with what it was sent with. */
interface Sent {
  at: number; conv: string; client_id: string; state: "posting" | "sending" | "sent" | "refused";
  text?: string; mentions?: ComposerSend["mentions"]; library?: string;
}

function saveIfCurrent(key: string, expected: Sent | undefined, next: Sent | undefined, write = save): boolean {
  const current = readSaved<Sent>(key);
  if (current?.client_id !== expected?.client_id || current?.state !== expected?.state) return false;
  write(key, next);
  return true;
}

/* What became of a posted reminder: the outbox while it lists it, else the conversation. In neither (delivered
   and gone from this page, discarded, or never received) nothing is known, and replaying its key delivers at most
   one message. */
async function outcome(client: DaemonClient, account: ChatAccount, record: Sent): Promise<Sent> {
  const page = await client.chatMessages(record.conv, {}, account);
  const queued = page.pending?.find((p) => p.client_id === record.client_id);
  if (queued) return { ...record, state: queued.state === "refused" ? "refused" : "sending" };
  const found = page.messages?.find((m) => m.client_id === record.client_id);
  if (!found) return { ...record, state: "posting" };
  return { ...record, state: "sent", at: found.at ? found.at * 1000 : record.at, text: undefined };
}

export const firstName = (name?: string | null) => name?.trim().split(/\s+/)[0] || "teammate";
const fullName = (person: PersonDTO) => person.name?.trim() || "your teammate";

const sentKey = (account: ChatAccount, item: ShelfItem, person: PersonDTO) =>
  storageKey({ owner: account.sub, item: JSON.stringify(["remind", account.org, item.waiting_approval.plan, person.sub]) });

const today = (at: number) => new Date(at).toDateString() === new Date().toDateString();

/* What stands in the way of another reminder: one still on its way, or one delivered today. */
const blocking = (key: string) => {
  const sent = readSaved<Sent>(key);
  return sent && (sent.state === "sending" || (sent.state === "sent" && today(sent.at))) ? sent : undefined;
};

/* Reminders being set up or posted in this process, by record: a second one would post under its own key. */
const inFlight = new Set<string>();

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
  const [notice, setNotice] = useState<{ account: ChatAccount; text: string; stopped?: boolean }>();
  const account = verifiedChatAccount(chat);
  const served = chatServed(chat);
  const [saved, setSaved] = useState(0);
  const [listed, setListed] = useState<{ for: string; subs: ReadonlySet<string> }>();

  const waiting = inbox.flatMap((item) => isWaitingApproval(item) && item.waiting_approval ? [item as ShelfItem] : []);
  const waitingOn = [...new Map(waiting.flatMap((item) => item.waiting_approval.waiting_on)
    .flatMap((person) => person.sub ? [[person.sub, person] as const] : [])).values()];
  const who = account ? JSON.stringify([account.org, account.sub, account.gen]) : "";
  const asked = JSON.stringify([who, waitingOn.map(({ sub }) => sub).sort()]);

  // Who Team chat can message: the directory, and by name for those it leaves out (it is capped).
  useEffect(() => {
    if (!account || !served || !waitingOn.length) return;
    let live = true;
    (async () => {
      const subs = new Set<string>();
      const look = async (q: string) => {
        for (const row of (await client.chatPeople(q, undefined, account)).people) {
          if (row.kind === "person" && row.sub) subs.add(row.sub);
        }
      };
      await look("");
      for (const person of waitingOn) if (!subs.has(person.sub!) && person.name) await look(person.name);
      if (live && chatAccountFresh(store.getState().chat, account)) setListed({ for: who, subs });
    })().catch(() => {});
    return () => { live = false; };
  }, [asked, served, chat.avatarRevision]);

  // Where each reminder still on its way has got to: the conversation says.
  useEffect(() => {
    if (!account || !served) return;
    let live = true;
    for (const item of waiting) for (const person of item.waiting_approval.waiting_on) {
      if (!person.sub) continue;
      const key = sentKey(account, item, person);
      const record = readSaved<Sent>(key);
      if (!record || record.state === "sent") continue;
      outcome(client, account, record).then((next) => {
        if (!live || !chatAccountFresh(store.getState().chat, account)) return;
        if (next.state === record.state) return;
        if (!saveIfCurrent(key, record, next)) return;
        setSaved((n) => n + 1);
        if (next.state === "sent") setNotice({ account, text: `Reminder sent to ${fullName(person)}` });
        if (next.state === "refused") setNotice({ account, text: `Your reminder to ${fullName(person)} wasn't sent.`, stopped: true });
      }, () => {});
    }
    return () => { live = false; };
  }, [asked, served, chat.delivery, chat.reread, saved]);

  // Another account, or another session's Inbox: the box goes with what it was opened on.
  if (writing && (!chatAccountFresh(chat, writing.account) || writing.generation !== generation)) {
    setWriting(undefined);
    if (account) setNotice({ account, text: "Your account changed, so the reminder wasn't sent.", stopped: true });
  } else if (writing && writing.session !== session) setWriting(undefined);

  // The person the row is waiting on: the first in its order (the row's avatar) who can be messaged.
  const remindee = (item: ShelfItem) => account && served && item.doc && listed?.for === who
    ? item.waiting_approval.waiting_on.find(({ sub }) => sub && sub !== account.sub && listed.subs.has(sub)) : undefined;

  async function send(to: Writing, key: string, linked: string | undefined, message: ComposerSend) {
    const record = sentKey(to.account, to.item, to.person);
    // Checked before anything awaits, so a second send (a reopened box) cannot take its own key meanwhile.
    if (inFlight.has(record)) throw new Error(`Your reminder to ${fullName(to.person)} is already being sent.`);
    inFlight.add(record);
    try {
      await deliver(to, record, key, linked, message);
    } finally {
      inFlight.delete(record);
    }
  }

  async function deliver(to: Writing, record: string, key: string, linked: string | undefined, message: ComposerSend) {
    const currentAccount = () => chatAccountFresh(store.getState().chat, to.account)
      && store.getState().chatAccount.generation === to.generation;
    const check = () => {
      if (!currentAccount()) {
        throw new Error("Your account changed, so nothing was sent.");
      }
      if (!stillWaiting(store.getState().inbox, to)) throw new Error(`${fullName(to.person)} is no longer waiting on this.`);
    };
    check();
    // An unsent one may have been sent again from Team chat since, and a posting one may have arrived with its
    // reply lost: ask before posting another. A failed question throws, so nothing is posted and the draft stays.
    const last = readSaved<Sent>(record);
    if (last && last.state !== "sent") {
      const now = await outcome(client, to.account, last);
      check();
      // Another lookup may have saved first, with an older answer: unless that holds this one back, don't pick a key from it.
      const kept = saveIfCurrent(record, last, now);
      setSaved((n) => n + 1);
      if (!kept && !blocking(record)) throw new Error("Your last reminder changed. Try again.");
    }
    const blocked = blocking(record);
    if (blocked) throw new Error(blocked.state === "sending"
      ? `Your last reminder to ${fullName(to.person)} is still on its way.`
      : `You already reminded ${fullName(to.person)} today.`);
    // Still posting: the same text replays its key with what it was saved with (mentions and linked item too), which
    // the engine answers with the one message. Edited text waits for today to pass, since its key may have arrived;
    // accepted limit (supervisor): one reminder a day, so that is at worst one on each of two days.
    let latest = readSaved<Sent>(record);
    const posting = latest?.state === "posting" ? latest : undefined;
    if (posting && posting.text !== message.text && today(posting.at)) {
      throw new Error(`Your earlier reminder may have arrived: "${posting.text}". Send that one again, or send this one tomorrow.`);
    }
    // A refused row is never left behind under its own key, where Team chat could send it beside another one:
    // unchanged, that row is sent again; edited, it is discarded before the new text is posted.
    const refused = latest?.state === "refused" ? latest : undefined;
    const again = refused?.text === message.text ? refused : undefined;
    const pending = again ?? (posting?.text === message.text ? posting : undefined);
    const outgoing: ComposerSend = pending ? { ...message, mentions: pending.mentions ?? [] } : message;
    const doc = pending ? pending.library : linked;
    const { rejoins } = store.getState().chat;
    // A replay goes to the conversation it was posted in: the key is only the same message there.
    let conv = pending?.conv;
    if (!conv) {
      const made = await client.chatCreate({ type: "dm", members: [{ kind: "person", id: to.person.sub }] }, to.account);
      check();
      const current = store.getState().chat;
      if (!chatCreationFresh(current, rejoins, made.conv)) throw new Error("That conversation changed. Try again.");
      store.dispatch({ type: "chat_conv", conv: made.conv, row: { ...made, ...current.convs[made.conv] } });
      conv = made.conv;
    }
    if (refused && !again) {
      // Not confirmed (it may just have been sent again from Team chat): nothing is sent, and it is looked up again.
      try {
        await client.chatDiscard(refused.conv, refused.client_id, to.account);
      } catch (error) {
        if (currentAccount()) setSaved((n) => n + 1);
        throw error;
      }
      if (saveIfCurrent(record, refused, undefined)) latest = undefined;
      check();
    }
    const target = conv;
    const client_id = pending?.client_id ?? newClientId();
    // A replay that is still posting keeps the time of its first post, so repeated tries do not push the day forward.
    // Once answered, the time is when it was sent: a replay on a later day must not count as yesterday's.
    const keep = (state: Sent["state"]): Sent => ({ at: state === "posting" && pending && !again ? pending.at : Date.now(), conv: target, client_id, state,
      ...(state === "sent" ? {} : { text: outgoing.text, mentions: outgoing.mentions, ...(doc ? { library: doc } : {}) }) });
    const posted = keep("posting");
    const claim = () => {
      if (!saveIfCurrent(record, latest, posted, saveDurably)) throw new Error("Your last reminder changed. Try again.");
    };
    let answer: { state?: string };
    try {
      if (again) {
        claim();
        answer = await client.chatSendAgain(target, client_id, to.account);
      } else {
        answer = await postChat(store, client, { conv: target, account: to.account, membership: rejoins.get(target),
          draft: key, library: () => doc ?? null, clientId: client_id, posting: claim }, outgoing);
      }
    } catch (error) {
      // A refusal before the outbox took the key restores what was there before this post.
      if (refusedBeforeQueue(error)) saveIfCurrent(record, posted, latest);
      if (currentAccount()) setSaved((n) => n + 1);
      throw error;
    }
    if (answer.state === "refused") {
      saveIfCurrent(record, posted, keep("refused"));
      throw new Error("The server refused it.");
    }
    const sent = answer.state === "sent";
    const savedReply = saveIfCurrent(record, posted, keep(sent ? "sent" : "sending"));
    if (!currentAccount()) return;
    setSaved((n) => n + 1);
    setWriting((now) => now === to ? undefined : now);
    if (savedReply) setNotice({ account: to.account, text: sent ? `Reminder sent to ${fullName(to.person)}` : `Sending your reminder to ${fullName(to.person)}` });
  }

  const gone = writing && !stillWaiting(inbox, writing);
  const shelf: ShelfRemind = {
    offer(item) {
      const person = remindee(item);
      if (!person || !account) return;
      const sent = blocking(sentKey(account, item, person));
      return { name: firstName(person.name), sending: sent?.state === "sending",
        sentAt: sent?.state === "sent" ? sent.at : undefined };
    },
    writing: writing?.item,
    start(item) {
      const person = remindee(item);
      if (!person || !account) return;
      setNotice(undefined);
      setWriting({ item, person, account, generation, session });
    },
    cancel: () => setWriting(undefined),
    box: () => writing && <RemindBox key={JSON.stringify([writing.account, writing.item.waiting_approval.plan, writing.person.sub])}
      writing={writing} gone={!!gone} kept={readSaved<Sent>(sentKey(writing.account, writing.item, writing.person))}
      onSend={send} onCancel={() => setWriting(undefined)} />,
  };
  return { shelf, notice: notice && chatAccountFresh(chat, notice.account) ? notice : { text: "", stopped: false } };
}

function RemindBox({ writing: to, gone, kept, onSend, onCancel }: {
  writing: Writing; gone: boolean; kept?: Sent; onCancel(): void;
  onSend(to: Writing, key: string, linked: string | undefined, message: ComposerSend): Promise<void>;
}) {
  const { item, person, account } = to;
  const key = `remind:${JSON.stringify([account.org, account.sub, item.waiting_approval.plan, person.sub])}`;
  const [text, setText] = useDraftText(key);
  const [linked, setLinked] = useDraftLink(key);
  // A new note starts with the item linked, and with an unsent one's text; a kept one stays as it was left.
  useEffect(() => {
    if (text) return;
    if (kept?.text) setText(kept.text);
    // An unsent one comes back with the link it was saved with, or none; any other starts with the item's.
    const doc = kept?.text ? kept.library : item.doc;
    if (!linked && doc) setLinked({ id: doc, title: item.detail ?? "" } as AnalysisDoc);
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
