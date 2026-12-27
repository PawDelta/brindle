/* The readers' shared chrome: Back (Esc) and Keep, for a framed visual and a plan alike. */

import { createContext, useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import type { Attachment } from "../../../api/attachments";
import type { VisualDTO } from "../../../api/client";
import { plain } from "../../../api/wording";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { LoadingButton } from "../../../components/LoadingButton";
import { ArrowLeftIcon, BookmarkIcon } from "../../../components/icons";
import { StateMark } from "../../../components/StateMark";
import { button } from "../../../components/ui";
import { useEscapeOwner } from "../../../escape";
import { PageOnTop, useTopEffect } from "../../../lib/inFront";
import { StoreContext } from "../../../store/useStore";
import type { VisualsClient } from "./client";

export function VisualAuthor({ visual, showAvatar = true }: { visual: Pick<VisualDTO, "by" | "session">; showAvatar?: boolean }) {
  if (visual.by !== visual.session && visual.by !== "supervisor") return <>{visual.by}</>;
  if (!showAvatar) return <>brindle</>;
  return <span className="inline-flex items-center gap-1 align-middle"><BrindleAvatar small />brindle</span>;
}

export const message = (e: unknown) => plain(e instanceof Error ? e.message : String(e));

export const fileName = (path: string) => path.split(/[\\/]/).pop() || path;

export function useMarkVisualRead(client: Pick<VisualsClient, "markVisualRead">, visual: VisualDTO | null, onRead?: (id: string, rev: number) => void) {
  const id = visual?.id;
  const rev = visual?.rev ?? 0;
  // A revision published while the page is covered hasn't been seen: it is marked on the way back.
  const onTop = useContext(PageOnTop);
  const unread = onTop && !!visual?.unread;
  const store = useContext(StoreContext);
  const readRef = useRef(onRead);
  readRef.current = onRead;
  useEffect(() => {
    if (!id || !unread) return;
    client.markVisualRead(id, rev).then((reply) => {
      // Its Inbox card goes now: the read event can come much later on a busy machine. A question
      // waits for its answer, and a revision published since is still unread.
      const now = reply as VisualDTO | undefined;
      if (now && !now.unread && !now.options?.length && !now.choices?.length) store?.dispatch({ type: "visual_read", id, rev: now.rev });
      readRef.current?.(id, rev);
    }, () => undefined);
  }, [client, store, id, rev, unread]);
}

/* A browser File (picker, paste) as the upload body: its bytes, base64. */
export function fileAttachment(file: File): Promise<Attachment> {
  return new Promise((done, fail) => {
    const reader = new FileReader();
    reader.onload = () => done({ name: file.name || "pasted-file", data_base64: String(reader.result).split(",")[1] ?? "" });
    reader.onerror = () => fail(new Error("couldn't read the file"));
    reader.readAsDataURL(file);
  });
}

/* Esc goes back, unless a field or menu took it first. In a field, Esc first lets go of it, so a
   half-typed note isn't lost. */
export function useEscBack(onBack: () => void) {
  const back = useRef(onBack);
  back.current = onBack;
  useEscapeOwner();
  useTopEffect(() => {
    const esc = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      e.preventDefault();
      e.stopPropagation();
      const typing = e.target instanceof HTMLElement && e.target.closest("input, textarea");
      if (typing) (typing as HTMLElement).blur();
      else back.current();
    };
    window.addEventListener("keydown", esc);
    return () => window.removeEventListener("keydown", esc);
  }, []);
  return back;
}

export const BackOwnsEscape = createContext(true);

/* Back (Esc), with the sap badge when the agent asks something new while this is open. */
export function BackButton({ onBack, label = "Back", asking }: { onBack(): void; label?: string; asking?: boolean }) {
  const escape = useContext(BackOwnsEscape);
  return (
    <button type="button" className={`${button} relative pl-2 pr-2`} onClick={onBack} title={escape ? `${label} (Esc)` : label} data-testid="visual-back">
      <ArrowLeftIcon size={15} className="text-ink-2" />
      {label}
      {escape && <kbd className="ml-0.5 rounded-[3px] border border-line bg-surface-2 px-1 font-mono text-[10px] font-medium leading-4 text-ink-3">Esc</kbd>}
      {asking && <StateMark mark="waiting" className="absolute -right-1 -top-1" label="the agent asks something new" />}
    </button>
  );
}

/* Keep / Kept, for any visual of the session (a plan too). */
export function KeepButton({ client, visual, onKept }: { client: Pick<VisualsClient, "keepVisual" | "unkeepVisual">; visual: VisualDTO; onKept(v: VisualDTO): void }) {
  const [keeping, setKeeping] = useState(false);
  const [keepError, setKeepError] = useState<string | null>(null);
  const scope = useRef<object | null>(null);
  useLayoutEffect(() => {
    scope.current = {};
    setKeeping(false);
    setKeepError(null);
    return () => { scope.current = null; };
  }, [client, visual.id, visual.rev]);
  const keep = async () => {
    const request = scope.current;
    setKeeping(true);
    setKeepError(null);
    try {
      const result = await (visual.kept ? client.unkeepVisual(visual.id) : client.keepVisual(visual.id));
      if (scope.current === request) onKept(result);
    } catch (e) {
      if (scope.current === request) setKeepError(message(e));
    } finally {
      if (scope.current === request) setKeeping(false);
    }
  };
  return (
    <>
      {keepError && <span className="text-xs text-fail">{keepError}</span>}
      <LoadingButton className={`${button} ${visual.kind === "plan" ? "gap-1.5 px-2 text-xs" : "pl-2.5"} ${visual.kept ? "border-line-strong bg-here" : ""}`} busy={keeping} disabled={keeping} aria-pressed={visual.kept} title={visual.kept ? "Kept in Library › Kept docs, updated with each change (click to remove)" : "Keep a copy in Library › Kept docs"} data-testid="visual-keep" onClick={() => void keep()}>
        <BookmarkIcon size={visual.kind === "plan" ? 13 : 15} filled={visual.kept} className={visual.kept ? "text-ink" : "text-ink-2"} />
        {visual.kept && visual.kind !== "plan" ? "Kept" : "Keep"}
      </LoadingButton>
    </>
  );
}
