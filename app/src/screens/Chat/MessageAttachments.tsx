/* What a message carries beside its text (Team chat card l2; docs/design/team-chat/spec.md, section 5.8):
   its files, each a download through this machine's daemon (kept here once fetched), and its Library
   document as a LibraryCard. The card's stage and access are read from the daemon
   (client.chatLibraryLinks); the last answer is shown while it is read again (ChatState.cards), and stays
   when that read fails. With no answer yet, the message's own snapshot (title and kind) is shown. Open is
   offered unless locked, since the Library itself still decides what the person may read. */

import { useContext, useEffect, useLayoutEffect, useRef, useState, useSyncExternalStore, type ReactElement } from "react";
import { createPortal } from "react-dom";
import type { DaemonClient } from "../../api/client";
import { sharedChatLibraryLinks } from "../../api/libraryReads";
import type { ChatLibraryReviewDTO } from "../../api/schema";
import { Sheet } from "../../components/Sheet";
import type { Route } from "../../routes";
import type { ChatCard, ChatFileDTO, ChatLibraryLinkDTO, ChatPostDTO } from "../../store/chat";
import { chatAccountFresh, verifiedChatAccount } from "../../store/chatAccount";
import { useLibraryDocChanges } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { useRequestAccess } from "../Library/useRequestAccess";
import { attachmentDetails, attachmentLabel, attachmentLine, attachmentLink, attachmentTitle } from "./attachmentStyles";
import { isChatImage } from "./chatFiles";
import { CodeCard, useNearCode } from "./CodeCard";
import { CODE_PREVIEW_BYTES } from "./codeHighlight";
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

export function hasFileNamesAsBody({ text, files }: ChatPostDTO): boolean {
  if (!text || !files?.length || files.some((file) => !file.name)) return false;
  const names = files.map((file) => file.name).join("\n");
  if (text === names) return true;
  // A note that only counts the files marks none of their chips, so the text that says it stays.
  const note = MASKED_NOTE.exec(text);
  return text.startsWith(`${names}\n\n(`) && note?.index === names.length + 1 && !/^\d+ of the files$/.test(note[1]);
}

function ImagePreview({ file, type, name, client }: { file: string; type: string; name: string; client: DaemonClient }) {
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const [url, setUrl] = useState<string | null>(null);
  const [open, setOpen] = useState(false);
  // Held only while the row is near or the image is open: a channel's messages can hold far more than fits in memory.
  const [near, setNear] = useState(typeof IntersectionObserver === "undefined");
  const [waiting, setWaiting] = useState(true);
  const shown = waiting || !!url;
  const wanted = near || open;
  // The space it takes, kept while it is let go, so that the messages below don't move.
  const [size, setSize] = useState<{ width: number; height: number }>();
  const space = useRef<HTMLDivElement>(null);
  useEffect(() => {
    const el = space.current;
    if (!el || typeof IntersectionObserver === "undefined") return;
    const observer = new IntersectionObserver((entries) => {
      const isNear = entries[entries.length - 1].isIntersecting;
      if (!isNear) setSize({ width: el.offsetWidth, height: el.offsetHeight });
      setNear(isNear);
    }, { root: el.closest('[role="log"]'), rootMargin: "800px 0px" });
    observer.observe(el);
    return () => observer.disconnect();
  }, [shown]);
  const trigger = useRef<HTMLButtonElement>(null);
  const fail = useRef<() => void>(undefined);
  useLayoutEffect(() => {
    setUrl(null);
    setOpen(false);
    const allowed = !!store && !!account && chatAccountFresh(store.getState().chat, account);
    setWaiting(allowed);
    if (!wanted || !allowed) return;
    const controller = new AbortController();
    const fresh = () => !controller.signal.aborted && chatAccountFresh(store.getState().chat, account);
    let objectUrl: string | undefined;
    const dispose = () => {
      unsubscribe();
      controller.abort();
      if (objectUrl) URL.revokeObjectURL(objectUrl);
      objectUrl = undefined;
    };
    const hide = () => {
      dispose();
      setWaiting(false);
      setUrl(null);
      setOpen(false);
    };
    let link = store.getState().chat.link;
    let returns = 0;   // times chat came back since this effect began
    let missing = false;
    const unsubscribe = store.subscribe(() => {
      if (!fresh()) return hide();
      const before = link;
      link = store.getState().chat.link;
      if (link !== "live" || before === "live") return;
      returns++;
      if (missing) void load();
    });
    fail.current = hide;
    const load = async () => {
      const asked = returns;
      missing = false;
      try {
        const blob = await client.chatFileBytes(file, account, controller.signal);
        if (!fresh()) return;
        // The daemon serves generic bytes. Give the image decoder the allowed raster type.
        objectUrl = URL.createObjectURL(blob.slice(0, blob.size, type));
        setUrl(objectUrl);
      } catch {
        if (!fresh()) return;
        // Not here yet: read it again when chat is back, which may have been while this read failed.
        if (asked !== returns && link === "live") void load();
        else {
          missing = true;
          setWaiting(false);
        }
      }
    };
    void load();
    return dispose;
  }, [account, client, file, store, type, wanted]);
  if (!shown) return null;
  const close = () => {
    setOpen(false);
    trigger.current?.focus();
  };
  return (
    <div ref={space} className={`mb-1 max-w-full ${url ? "w-fit" : "h-60 w-96 rounded-md border border-line bg-surface-2"}`} style={url ? undefined : size}>
      {url && <button ref={trigger} type="button" aria-label={`Open ${name}`} aria-haspopup="dialog" onClick={() => setOpen(true)}
        className="block max-w-full cursor-zoom-in overflow-hidden rounded-md border border-line focus-visible:outline-2 focus-visible:outline-ink">
        <img src={url} alt={name} className="max-h-60 w-auto max-w-full object-contain" onError={() => fail.current?.()} />
      </button>}
      {url && open && createPortal(
        <Sheet label={name} title={<span className="[overflow-wrap:anywhere]">{name}</span>} fixed wide onClose={close}>
          <img src={url} alt={name} className="m-auto max-h-full max-w-full object-contain" onError={() => fail.current?.()} />
        </Sheet>, document.body)}
    </div>
  );
}

function FileChip({ file, client }: { file: ChatFileDTO; client: DaemonClient }): ReactElement {
  const store = useContext(StoreContext);
  const [account] = useState(() => store && verifiedChatAccount(store.getState().chat));
  const freshAccount = () => !!(store && account && chatAccountFresh(store.getState().chat, account));
  const current = useSyncExternalStore(store?.subscribe ?? noSubscribe, freshAccount);
  const row = useRef<HTMLLIElement>(null);
  const eligible = current && !isChatImage(file.type) && (file.size ?? 0) <= CODE_PREVIEW_BYTES;
  const near = useNearCode(row, eligible);
  const [preview, setPreview] = useState<{ client: DaemonClient; name: string; text: string; language: string }>();
  const name = file.name || "file";
  const type = file.type;
  const code = eligible && preview?.client === client && preview.name === name ? preview : undefined;
  useEffect(() => {
    if (!near || !account || !store || code) return;
    const controller = new AbortController();
    const fresh = () => !controller.signal.aborted && chatAccountFresh(store.getState().chat, account);
    let link = store.getState().chat.link;
    let returns = 0;   // times chat came back since this effect began
    let failed = false;
    const load = async () => {
      const asked = returns;
      failed = false;
      try {
        const { attachmentLanguage } = await import("./codeLanguages");
        const language = attachmentLanguage(name, type);
        if (language === undefined || !fresh()) return;
        const blob = await client.chatFileBytes(file.file, account, controller.signal, CODE_PREVIEW_BYTES);
        if (blob.size > CODE_PREVIEW_BYTES || !fresh()) return;
        const text = new TextDecoder("utf-8", { fatal: true }).decode(await blob.arrayBuffer());
        // Text source can have whitespace controls, but binary headers and NULs cannot be source.
        if (/[\u0000-\u0008\u000e-\u001f\u007f]/.test(text) || !fresh()) return;
        setPreview({ client, name, text, language });
      } catch {
        if (!fresh()) return;
        if (asked !== returns && link === "live") void load();
        else failed = true;
      }
    };
    const unsubscribe = store.subscribe(() => {
      if (!fresh()) return controller.abort();
      const before = link;
      link = store.getState().chat.link;
      if (link !== "live" || before === "live") return;
      returns++;
      if (failed) void load();
    });
    void load();
    return () => {
      controller.abort();
      unsubscribe();
    };
  }, [near, account, store, client, file.file, name, type, code]);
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
  const downloadButton = (label: string, className: string) => (
    <button type="button" data-action="file-download" data-busy={busy || undefined} disabled={busy}
      aria-label={`Download ${name}`} className={`${className} disabled:opacity-50`}
      onClick={download}>{label}</button>
  );
  return (
    <li ref={row} className={code ? "min-w-0" : attachmentLine} data-testid="chat-file" data-file={file.file}>
      {code ? <>
        <CodeCard text={code.text} name={name} language={code.language} download={downloadButton("Download", "text-xs hover:underline")} />
        {file.masked && <p className={attachmentDetails} data-field="masked">secrets masked</p>}
        {error && <p role="alert" className={`${attachmentDetails} text-fail`}>{error}</p>}
      </> : <>
        <span className={attachmentLabel}>{file.type?.startsWith("image/") ? "Image" : "File"}</span>
        <div className="min-w-0">
          {file.type && isChatImage(file.type) && <ImagePreview file={file.file} type={file.type} name={name} client={client} />}
          {downloadButton(name, `${attachmentTitle} ${attachmentLink}`)}
          {(fileSize || file.masked) && <p className={attachmentDetails}>
            {fileSize && <span className="whitespace-nowrap">{fileSize}</span>}
            {file.masked && <span data-field="masked">{fileSize && " · "}secrets masked</span>}
          </p>}
          {error && <p role="alert" className={`${attachmentDetails} text-fail`}>{error}</p>}
        </div>
      </>}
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
  const showing = useRef(details);
  showing.current = details;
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
      // No link left for a card that was shown: nothing the person is in links the doc, so it locks.
      const link = got.links.find((l) => l.doc === doc)
        ?? (same(showing.current)?.link && { doc, title, kind, access: false });
      const card = link && { link, review: link.access !== false ? got.review : undefined };
      setDetails({ doc, client, ...card });
      keep(card);
    }, () => {
      // Couldn't check: the last card stays as it was.
      if (freshRead()) setDetails((previous) => ({ ...(same(previous) ?? { doc, client }), failed: true }));
    });
    return () => { live = false; };
  }, [client, doc, conv, title, kind, generation, store, account, current]);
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
