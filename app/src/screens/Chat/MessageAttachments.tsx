/* What a message carries beside its text (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   its files, each a download through this machine's daemon (kept here once fetched), and its Library
   document as a LibraryCard. The card's stage and access are read from the daemon
   (client.chatLibraryLinks); the last answer is shown while it is read again (ChatState.cards), and stays
   when that read fails. With no answer yet, the message's own snapshot (title and kind) is shown. Open is
   offered unless locked, since the Library itself still decides what the person may read. */

import { useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { sharedChatLibraryLinks } from "../../api/libraryReads";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import type { Route } from "../../routes";
import type { ChatCard, ChatFileDTO, ChatLibraryLinkDTO, ChatPostDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useLibraryDocChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { useRequestAccess } from "../Library/useRequestAccess";
import { attachmentDetails, attachmentLabel, attachmentLine, attachmentLink, attachmentTitle } from "./attachmentStyles";
import { LibraryCard } from "./LibraryCard";
import { ShareLinkedPlan, useChatPeople } from "./people";

export interface MessageAttachmentsProps {
  message: ChatPostDTO;
  client: DaemonClient;
  navigate(route: Route): void;
}

const size = (bytes?: number) => bytes == null ? "" : bytes < 1024 ? `${bytes} B`
  : bytes < 1024 * 1024 ? `${Math.round(bytes / 1024)} KB` : `${(bytes / 1024 / 1024).toFixed(1)} MB`;

/* A sent message's files carry no masked flag (the server keeps none): the line the sender's machine adds
   to the text names the masked ones (daemon routes_chat.py `masked_note`). */
const MASKED_NOTE = /(?:^|\n)\((.+): secrets were masked before upload\)$/;
const noted = (text: string | undefined, name: string | undefined) =>
  !!name && `, ${MASKED_NOTE.exec(text ?? "")?.[1] ?? ""}, `.includes(`, ${name}, `);

function FileChip({ file, client }: { file: ChatFileDTO; client: DaemonClient }): ReactElement {
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const cancel = useRef<(() => void) | null>(null);
  useLayoutEffect(() => () => cancel.current?.(), [store, client, file.file]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const download = async () => {
    if (cancel.current || !store || !account || !chatAccountFresh(store.getState().chat, account)) return;
    const controller = new AbortController();
    const fresh = () => !controller.signal.aborted && chatAccountFresh(store.getState().chat, account);
    const finish = () => {
      unsubscribe();
      cancel.current = null;
      setBusy(false);
    };
    const abort = () => {
      finish();
      controller.abort();
    };
    const unsubscribe = store.subscribe(() => {
      if (!fresh()) abort();
    });
    cancel.current = abort;
    setBusy(true);
    setError(null);
    try {
      const blob = await client.chatFileBytes(file.file, account, controller.signal);
      if (!fresh()) return;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = file.name || file.file;
      a.click();
      URL.revokeObjectURL(url);
    } catch (e) {
      if (fresh()) setError(e instanceof Error ? e.message : String(e));
    } finally {
      if (cancel.current === abort) finish();
    }
  };
  const fileSize = size(file.size);
  const fileName = file.name || "file";
  return (
    <li className={attachmentLine} data-testid="chat-file" data-file={file.file}>
      <span className={attachmentLabel}>{file.type?.startsWith("image/") ? "Image" : "File"}</span>
      <div>
        <button type="button" data-action="file-download" data-busy={busy || undefined} disabled={busy}
          aria-label={`Download ${fileName}`} className={`${attachmentTitle} ${attachmentLink} disabled:opacity-50`}
          onClick={download}>{fileName}</button>
        {(fileSize || file.masked) && <p className={attachmentDetails}>
          {fileSize && <span className="whitespace-nowrap">{fileSize}</span>}
          {file.masked && <span data-field="masked">{fileSize && " · "}secrets masked</span>}
        </p>}
        {error && <p role="alert" className={`${attachmentDetails} text-fail`}>{error}</p>}
      </div>
    </li>
  );
}

const noSubscribe = () => () => {};

function Library({ shown, client, navigate, author }: { shown: ChatLibraryLinkDTO; client: DaemonClient; navigate(route: Route): void; author?: string }) {
  const { doc, title, kind, stage: postedStage } = shown;
  const channel = useChatPeople();
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const fresh = () => !!(store && account && chatAccountFresh(store.getState().chat, account));
  const current = useSyncExternalStore(store?.subscribe ?? noSubscribe, fresh);
  const generation = useLibraryDocChanges(doc);
  const conv = channel?.conv;
  // Shown at once from the last answer (ChatState.cards), then read again.
  const [details, setDetails] = useState<{
    doc: string; client: DaemonClient; link?: ChatLibraryLinkDTO; review?: ChatLibraryReviewDTO | null; failed?: boolean;
  } | undefined>(() => {
    const kept = conv ? store?.getState().chat.cards[`${conv}:${doc}`] : undefined;
    return kept && { ...kept, doc, client };
  });
  // Keep the current card and its focused controls mounted while the same account reads again.
  const latest = current && details?.client === client && details.doc === doc ? details : undefined;
  const access = latest?.link && (latest.link.access ?? true);
  const postedPlan = kind === "plan" || (!!postedStage && kind !== "decision" && kind !== "backlog_item");
  const link = { ...(access ? latest?.link : undefined), doc, title: latest?.link?.title ?? title,
    kind: latest?.link?.kind ?? kind, access };
  const request = useRequestAccess(client, doc, account, fresh);
  useEffect(() => {
    if (!current || !store || !account) {
      setDetails(undefined);
      return;
    }
    let live = true;
    const freshRead = () => live && chatAccountFresh(store.getState().chat, account)
      && (store.getState().libraryDocChanges.get(doc) ?? 0) === generation;
    const { swept, rejoins } = store.getState().chat;
    const membership = conv ? rejoins.get(conv) : undefined;
    const keep = (card?: ChatCard) => {
      if (conv) store.dispatch({ type: "chat_card", conv, doc, gen: account.gen, swept, membership, card });
    };
    const same = (previous: typeof details) => previous?.client === client && previous.doc === doc ? previous : undefined;
    sharedChatLibraryLinks(client, doc, generation, account).then((got) => {
      if (!freshRead()) return;
      const link = got.links.find((l) => l.doc === doc);
      if (link) {
        const card = { link, review: link.access !== false ? got.review : undefined };
        setDetails({ doc, client, ...card });
        keep(card);
      } else {
        // An answer that vouches for no card: only a locked one stays.
        setDetails((previous) => same(previous)?.link?.access === false ? previous : { doc, client });
        if (!conv || store.getState().chat.cards[`${conv}:${doc}`]?.link.access !== false) keep();
      }
    }, () => {
      // Couldn't check: the last card stays as it was.
      if (freshRead()) setDetails((previous) => ({ ...(same(previous) ?? { doc, client }), failed: true }));
    });
    return () => { live = false; };
  }, [client, doc, conv, generation, store, account, current]);
  return (
    <LibraryCard link={link} postedPlan={postedPlan} me={account?.sub} review={latest?.review} request={request}
      loading={current && !latest} unavailable={!!latest && (!latest.link || !!latest.failed)}
      share={channel?.channel && access && author === account?.sub && <ShareLinkedPlan client={client} conv={channel.conv} doc={doc} />}
      onOpen={() => navigate({ screen: "shared-design", doc: link.doc, title: link.title ?? undefined })} />
  );
}

export function MessageAttachments({ message, client, navigate }: MessageAttachmentsProps): ReactElement | null {
  const files = message.files ?? [];
  const library = message.library ?? [];
  if (!files.length && !library.length) return null;
  return (
    <div data-testid="message-attachments">
      {files.length > 0 && <ul>{files.map((f) => <FileChip key={f.file} client={client}
        file={{ ...f, masked: f.masked || noted(message.text, f.name) }} />)}</ul>}
      {library.map((l) => <Library key={l.doc} shown={l} client={client} navigate={navigate} author={message.by?.sub} />)}
    </div>
  );
}
