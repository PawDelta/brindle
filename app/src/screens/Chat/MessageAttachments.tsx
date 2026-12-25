/* What a message carries beside its text (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   its files, each a download through this machine's daemon (kept here once fetched), and its Library
   document as a LibraryCard. The card's stage and access are read once from the daemon
   (client.chatLibraryLinks); until then, and when that read fails, the message's own snapshot (title and
   kind) is shown and Open is offered, since the Library itself still decides what the person may read. */

import { useContext, useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { sharedChatLibraryLinks } from "../../api/libraryReads";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import type { Route } from "../../routes";
import type { ChatFileDTO, ChatLibraryLinkDTO, ChatPostDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useLibraryDocChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { LibraryCard } from "./LibraryCard";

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
    <li className="mt-0.5 text-xs leading-5 text-ink-3 [overflow-wrap:anywhere]" data-testid="chat-file" data-file={file.file}>
      <button type="button" data-action="file-download" data-busy={busy || undefined} disabled={busy}
        aria-label={`Download ${fileName}`} className="mr-2 max-w-full text-left text-ink underline underline-offset-[3px] disabled:opacity-50"
        onClick={download}>{fileName}</button>
      {fileSize && <span className="whitespace-nowrap">{fileSize}</span>}
      {file.masked && <span data-field="masked">{fileSize && " · "}secrets masked</span>}
      {error && <p role="alert" className="text-fail">{error}</p>}
    </li>
  );
}

function Library({ shown, client, navigate }: { shown: ChatLibraryLinkDTO; client: DaemonClient; navigate(route: Route): void }) {
  const { doc } = shown;
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const generation = useLibraryDocChanges(doc);
  const [details, setDetails] = useState<{ link: ChatLibraryLinkDTO; generation: number; review?: ChatLibraryReviewDTO | null }>();
  const link = { ...shown, ...details?.link };
  const [asked, setAsked] = useState<"sending" | "sent" | "failed">();
  useEffect(() => {
    let live = true;
    setDetails((previous) => previous?.link.access === false ? previous : undefined);
    if (!store || !account || !chatAccountFresh(store.getState().chat, account)) return;
    sharedChatLibraryLinks(client, doc, generation, account).then((got) => {
      if (!live || !chatAccountFresh(store.getState().chat, account)) return;
      const link = got.links.find((l) => l.doc === doc);
      setDetails({ link: link ?? { doc, access: false }, generation, review: link?.access ? got.review : undefined });
      if (link?.access) setAsked(undefined);   // access lost again later can be asked for again
    }, () => undefined);
    return () => { live = false; };
  }, [client, doc, generation, store, account]);
  const ask = () => {
    if (!store || !account || !chatAccountFresh(store.getState().chat, account)) return;
    setAsked("sending");
    client.writeSharedDesign(doc, "access-requests", { role: "comment" }, account)
      .then(() => setAsked("sent"), () => setAsked("failed"));
  };
  return (
    <LibraryCard link={link} me={account?.sub} review={details?.generation === generation ? details.review : undefined}
      asked={asked} onAsk={ask}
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
      {library.map((l) => <Library key={l.doc} shown={l} client={client} navigate={navigate} />)}
    </div>
  );
}
