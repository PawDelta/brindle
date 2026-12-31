/* What a channel and a thread share for sending: the send itself, which the daemon queues in its outbox
   and answers with the pending row, and that row as it shows until its message arrives, with Send again
   and Discard once the server refused it (Team chat card c1; docs/design/team-chat/spec.md, section 5.6). */

import { useLayoutEffect, useRef, useState, type ReactElement } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { PersonAvatar } from "../../components/PersonAvatar";
import { button, quiet } from "../../components/ui";
import { chatDraftKey, chatWindow, sendChatPending, type ChatFileDTO, type ChatPendingDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useAppState, useStore } from "../../store/useStore";
import { draftIdentity, type ComposerSend } from "../Session/Chat/Composer";
import { ChatProse } from "./ChatProse";
import { storedName } from "./chatFiles";
import { chatBudgetLabel, chatBytesLeft } from "./chatText";
import { personName, useChatPeople } from "./people";

/* A send's idempotency key: the daemon's outbox sends it once, and its message carries it back. */
export function newClientId(): string {
  const c = globalThis.crypto;
  if (typeof c.randomUUID === "function") return c.randomUUID();
  // randomUUID is missing on a plain http page; getRandomValues is not.
  return Array.from(c.getRandomValues(new Uint8Array(16)), (b) => b.toString(16).padStart(2, "0")).join("");
}

/* Capture the rendered account. The store may change before cleanup, or the daemon may switch
   before the store, so check locally and send the same identity with each action. */
export function useAccountGuard(conv?: string) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  const membership = conv === undefined ? undefined : chat.rejoins.get(conv);
  const live = useRef(true);
  useLayoutEffect(() => {
    live.current = true;
    return () => { live.current = false; };
  }, []);
  // The account and membership still stand, whether or not this view is still mounted.
  const current = () => {
    const chat = store.getState().chat;
    return !!account && chatAccountFresh(chat, account)
      && (conv === undefined || (!!chat.convs[conv] && chat.rejoins.get(conv) === membership));
  };
  const fresh = () => live.current && current();
  const requireAccount = () => {
    if (!account || !fresh()) throw new Error("The Team chat account changed.");
    return account;
  };
  return { fresh, current, requireAccount };
}

// The daemon may have queued a post even when its reply never reached the composer.
// Keep its key and staged files with the draft until acknowledgement or an edit.
const attempts = new WeakMap<object, ComposerSend & {
  doc: string | null; staged: ChatFileDTO[]; client_id: string;
  gen: number; membership: number | undefined; unresolvedPosts: number;
}>();

/* How many people each `@here` message of this window notified, by its client id, as counted when sent. */
const hereCounts = new Map<string, number>();
export const hereCount = (client_id?: string | null) => (client_id ? hereCounts.get(client_id) : undefined);

/* A composer's send, posted to `conv` (or, with `root`, its thread); its pending row goes in the window. */
/* l2: each file goes into the outbox first (its key names it in the message), and `library` (a Library doc id)
   rides with the message; the daemon uploads the files before the message that names them. `notified`: how
   many people an `@here` reaches now. */
export function useChatSend(client: DaemonClient, conv: string, root?: number, library?: () => string | null, notified?: () => number | undefined) {
  const store = useStore();
  const chat = useAppState((s) => s.chat);
  const account = verifiedChatAccount(chat);
  const membership = chat.rejoins.get(conv);
  return async (send: ComposerSend) => {
    await postChat(store, client, { conv, root, account, membership, library, notified }, send);
  };
}

/* A refusal that came before the outbox took the message, so nothing is queued under its key. */
export const refusedBeforeQueue = (error: unknown) => error instanceof DaemonError
  && (error.requestNotSent || error.code === "chat_connecting"
    || (error.status >= 400 && error.status < 500 && error.status !== 408 && error.code !== "http"));

/* The one send path. `draft` keys the reused client_id when the text is not the conversation's own draft (the
   Inbox's reminder). `clientId` is the key to post under (a saved reminder's, so a replay is the same send), and
   `posting` runs with that key just before the POST goes out. Resolves with what the daemon answered. */
export async function postChat(store: ReturnType<typeof useStore>, client: DaemonClient,
  { conv, root, account, membership, library, notified, draft, clientId, posting }: {
    conv: string; root?: number; account: ReturnType<typeof verifiedChatAccount>; membership?: number;
    library?: () => string | null; notified?: () => number | undefined; draft?: string;
    clientId?: string; posting?: (client_id: string) => void;
  }, { text: draftText, mentions: resolved, here, files = [] }: ComposerSend): Promise<{ client_id: string; state?: string }> {
    const fileOnly = !draftText.trim() && files.length > 0;
    // Validate the full body, including expanded pastes.
    const validate = (body: string) => {
      if (!body.trim()) throw new Error("Add a message before sending.");
      const remaining = chatBytesLeft(body);
      if (remaining < 0) throw new Error(chatBudgetLabel(remaining));
      for (const character of body) {
        if (/^[\uD800-\uDFFF]$/u.test(character)) throw new Error("Remove invalid Unicode characters before sending.");
      }
    };
    // Validate before staging files: for a file-only message the names the daemon will give them, twice, since it
    // adds a note naming the files it masked secrets in (routes_chat.py masked_note).
    const names = fileOnly ? files.map((f) => storedName(f.name)) : [];
    validate(fileOnly ? `${names.join("\n")}\n\n(${names.join(", ")}: secrets were masked before upload)` : draftText);
    // Before the post nothing was sent: refuse, so the composer keeps the draft (it stays under the
    // account it was typed under) instead of clearing text that went nowhere.
    const changed = () => new Error("The account changed before this was sent.");
    if (!account) throw changed();
    const stale = () => {
      const current = store.getState().chat;
      return !chatAccountFresh(current, account) || current.removed.get(account.org)?.has(conv)
        || current.rejoins.get(conv) !== membership;
    };
    if (stale()) throw changed();
    const identity = draftIdentity(draft ?? chatDraftKey(store.getState().chat, conv, root));
    const doc = library?.() ?? null;
    // Directory results can change while the same draft is open. Replay the original recipients.
    let attempt = attempts.get(identity);
    // Before POST, a new membership needs fresh staging. After POST, replay the exact
    // payload and id even across a break, since the daemon may already have accepted it.
    if (!attempt || (!attempt.unresolvedPosts && (attempt.gen !== account.gen || attempt.membership !== membership)) ||
        attempt.text !== draftText || attempt.here !== here || attempt.doc !== doc || attempt.files.length !== files.length ||
        (clientId !== undefined && attempt.client_id !== clientId) ||
        attempt.files.some((f, i) => f.name !== files[i].name || f.data_base64 !== files[i].data_base64)) {
      attempt = { text: draftText, mentions: resolved, here, doc, files, staged: [], client_id: clientId ?? newClientId(),
        gen: account.gen, membership, unresolvedPosts: 0 };
      attempts.set(identity, attempt);
      const count = here ? notified?.() : undefined;
      if (count !== undefined) hereCounts.set(attempt.client_id, count);
    }
    const { staged, client_id, mentions } = attempt;
    for (const f of files.slice(staged.length)) {
      if (stale()) throw changed();
      const file = await client.chatUpload(conv, f, account);
      if (stale()) throw changed();
      staged.push(file);
    }
    if (stale()) throw changed();
    const keys = staged.map((f) => f.file);
    // Use the daemon's names so the received message can recognize its own attachment list.
    const text = fileOnly ? staged.map((f, i) => f.name ?? files[i].name).join("\n") : draftText;
    if (fileOnly) validate(text);
    let answered: string | undefined;
    await sendChatPending(store, { conv, root, client_id }, async () => {
      posting?.(client_id);
      attempt.unresolvedPosts++;
      try {
        const row = await client.chatPost(conv, { text, client_id, ...(root ? { root } : {}),
          ...(mentions.length ? { mentions } : {}), ...(here ? { here } : {}),
          ...(keys.length ? { files: keys } : {}), ...(doc ? { library: doc } : {}) }, account);
        answered = row.state;
        return row;
      } catch (error) {
        // A refusal before queue insertion resolves only this POST. An older
        // lost response still requires replaying the identical files and id.
        if (refusedBeforeQueue(error)) attempt.unresolvedPosts--;
        throw error;
      }
    }, () => !stale());
    if (attempts.get(identity) === attempt) attempts.delete(identity);
    return { client_id, state: answered };
}

/* One message on its way: dimmed while it waits; refused, the reason, Send again and Discard. `removed`:
   its conversation is gone (the Inbox's row), so it offers Copy in place of Send again. */
export function PendingRow({ client, pending, me, removed = false }: { client: DaemonClient; pending: ChatPendingDTO; me: string; removed?: boolean }): ReactElement {
  const store = useStore();
  const profile = useAppState((s) => me && s.chat.me?.sub === me ? s.chat.me : undefined);
  const name = personName(useChatPeople()?.rows.get(me)) || personName(profile);
  const { fresh, requireAccount } = useAccountGuard(removed ? undefined : pending.conv);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const refused = pending.state === "refused";
  const { operation, seq, conv, root } = pending;
  const action = operation === "edit" ? "Edit" : operation === "delete" ? "Delete" : null;
  const original = useAppState((s) => {
    if (!action || !conv || seq == null || pending.text) return;
    const target = chatWindow(s.chat, conv, root ?? undefined)?.messages.find((m) => m.seq === seq);
    return target?.deleted ? undefined : target?.text;
  });
  const content = pending.text || original;
  const act = (work: () => Promise<void>) => {
    setBusy(true);
    setError(null);
    work().catch((e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setBusy(false));
  };
  return (
    <div className={`grid items-start gap-3 ${removed ? "grid-cols-[24px_minmax(0,1fr)] px-4 py-2" : "grid-cols-[28px_minmax(0,1fr)]"} ${refused ? "" : "opacity-[var(--dim)]"}`} data-mine={me ? true : undefined} data-operation={operation}>
      {removed && !me ? <span aria-hidden /> : <PersonAvatar name={name.replace(/^@/, "")} quiet you={!!me} />}
      <div className="min-w-0">
        {name && <p className="text-sm font-semibold text-ink">{name}</p>}
        {operation === "request" && <p className="text-[12.5px] font-medium text-ink-2">Work request</p>}
        {action && <p className="text-[12.5px] font-medium text-ink-2">
          {action} {root ? "reply" : "message"}{seq != null && ` #${seq}`}
        </p>}
        {content && <ChatProse text={content} />}
        {refused ? (
          <div role="alert" data-state="refused" className="mt-1 flex flex-wrap items-center gap-2 text-xs text-sap">
            <span className="inline-flex items-center gap-1.5"><span aria-hidden className="size-1.5 shrink-0 rounded-full bg-sap" />Not sent{pending.code ? ` (${pending.code})` : ""}.</span>
            {removed ? (content && (
              <button type="button" className={`${button} px-2 py-0.5 text-xs`} data-testid="unsent-copy" disabled={busy}
                onClick={() => act(() => navigator.clipboard.writeText(content))}>Copy</button>
            )) : <button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => act(async () => {
              if (!conv) throw new Error("Missing conversation.");
              await sendChatPending(store, pending, () => client.chatSendAgain(conv, pending.client_id, requireAccount()), fresh, "resend");
            })}>Send again</button>}
            <button type="button" className={`${quiet} px-1.5 py-0.5 text-xs`} disabled={busy} onClick={() => act(async () => {
              if (!conv) throw new Error("Missing conversation.");
              // Gone, or chat off: no account to hold it to. The daemon discards only its own account's rows.
              await client.chatDiscard(conv, pending.client_id, removed ? undefined : requireAccount());
              if (!fresh()) return;
              store.dispatch({ type: "chat_pending", mode: "discard", pending });
            })}>Discard</button>
          </div>
        ) : <p className="flex items-center gap-1.5 text-xs text-ink-3" data-state="waiting"><span aria-hidden className="size-1.5 shrink-0 rounded-full bg-ink-3" />Sending…</p>}
        {error && <p role="alert" className="text-xs text-sap">{error}</p>}
      </div>
    </div>
  );
}
