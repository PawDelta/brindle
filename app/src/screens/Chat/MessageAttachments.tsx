/* What a message carries beside its text (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   its files, each a download through this machine's daemon (kept here once fetched), and its Library
   document as a LibraryCard. The card's stage and access are read once from the daemon
   (client.chatLibraryLinks); until then, and when that read fails, the message's own snapshot (title and
   kind) is shown and Open is offered, since the Library itself still decides what the person may read. */

import { useContext, useEffect, useLayoutEffect, useRef, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { sharedChatLibraryLinks } from "../../api/libraryReads";
import { FileIcon } from "../../components/icons";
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
  return (
    <li className="flex items-center gap-2 text-[12.5px]" data-testid="chat-file" data-file={file.file}>
      <button type="button" data-action="file-download" data-busy={busy || undefined} disabled={busy}
        className="inline-flex max-w-[360px] items-center gap-1.5 rounded-md border border-line px-2 py-1 text-ink hover:bg-surface-2"
        onClick={download}>
        <FileIcon className="flex-none text-ink-3" />
        <span className="truncate">{file.name || "file"}</span>
        <span className="text-ink-3">{size(file.size)}</span>
      </button>
      {file.masked && <span className="text-ink-3" data-field="masked">secrets masked</span>}
      {error && <span role="alert" className="text-sap">{error}</span>}
    </li>
  );
}

function Library({ shown, client, navigate }: { shown: ChatLibraryLinkDTO; client: DaemonClient; navigate(route: Route): void }) {
  const { doc } = shown;
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const generation = useLibraryDocChanges(doc);
  const [details, setDetails] = useState<ChatLibraryLinkDTO>();
  const link = { ...shown, ...details };
  const [asked, setAsked] = useState(false);
  const [error, setError] = useState<string | null>(null);
  useEffect(() => {
    let live = true;
    setDetails(undefined);
    if (!store || !account || !chatAccountFresh(store.getState().chat, account)) return;
    sharedChatLibraryLinks(client, doc, generation, account).then((got) => {
      if (live && chatAccountFresh(store.getState().chat, account)) setDetails(got.links.find((l) => l.doc === doc));
    }, () => undefined);
    return () => { live = false; };
  }, [client, doc, generation, store, account]);
  const ask = () => {
    if (!store || !account || !chatAccountFresh(store.getState().chat, account)) return;
    setAsked(true);
    setError(null);
    client.writeSharedDesign(link.doc, "access-requests", { role: "comment" }, account).catch((e: unknown) => {
      if (!chatAccountFresh(store.getState().chat, account)) return;
      setAsked(false);
      setError(e instanceof Error ? e.message : String(e));
    });
  };
  return (
    <>
      <LibraryCard link={link} asked={asked} onAsk={ask}
        onOpen={() => navigate({ screen: "shared-design", doc: link.doc, title: link.title ?? undefined })} />
      {error && <p role="alert" className="text-[12.5px] text-sap">{error}</p>}
    </>
  );
}

export function MessageAttachments({ message, client, navigate }: MessageAttachmentsProps): ReactElement | null {
  const files = message.files ?? [];
  const library = message.library ?? [];
  if (!files.length && !library.length) return null;
  return (
    <div data-testid="message-attachments">
      {files.length > 0 && <ul className="mt-1.5 grid gap-1">{files.map((f) => <FileChip key={f.file} client={client}
        file={{ ...f, masked: f.masked || noted(message.text, f.name) }} />)}</ul>}
      {library.map((l) => <Library key={l.doc} shown={l} client={client} navigate={navigate} />)}
    </div>
  );
}
