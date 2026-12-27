/* The session header's way in: "Docs" with an icon. It opens the session's list: a plan that holds
   queued tasks pinned on top, then the open ones, newest first, and the decided ones folded under
   "Decided · N". Picking one opens it in the chat's place. The dot stays while a plan holds work,
   and otherwise shows an unread doc. No docs (or an engine without them): no button.
   While the list is read, a session known to have docs, or whose read failed (`expected`), has the
   button already. */

import { useEffect, useRef, useState } from "react";
import { useTopEffect } from "../../../lib/inFront";
import type { VisualDTO } from "../../../api/client";
import { FileIcon } from "../../../components/icons";
import { StateMark } from "../../../components/StateMark";
import { button, panel } from "../../../components/ui";
import { formatAge } from "../../../store/overview";
import { VisualAuthor } from "./chrome";
import { decided } from "./useVisuals";

export function VisualsButton({ visuals: read, expected = false, failed = false, onRetry, onOpen }: { visuals: VisualDTO[] | null; expected?: boolean; failed?: boolean; onRetry?(): void; onOpen(id: string): void }) {
  const [open, setOpen] = useState(false);
  const [foldOpen, setFoldOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);
  const hidden = read ? read.length === 0 : !expected;
  // The menu leaves with its button, and gives Escape back.
  useEffect(() => {
    if (hidden) setOpen(false);
  }, [hidden]);
  useTopEffect(() => {
    if (!open) return;
    const away = (e: MouseEvent) => {
      if (!box.current?.contains(e.target as Node)) setOpen(false);
    };
    const esc = (e: KeyboardEvent) => {
      if (e.key !== "Escape") return;
      e.preventDefault();
      setOpen(false);
    };
    window.addEventListener("mousedown", away);
    window.addEventListener("keydown", esc);
    return () => {
      window.removeEventListener("mousedown", away);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);
  if (hidden) return null;
  const visuals = read ?? [];
  const holding = visuals.find((v) => v.kind === "plan" && (v.holding ?? 0) > 0) ?? null;
  const notification = holding ? "holding" : visuals.some((v) => v.unread) ? "unread" : undefined;
  const pending = visuals.filter((v) => !decided(v) && v !== holding);
  const done = visuals.filter(decided);
  const pick = (id: string) => {
    setOpen(false);
    onOpen(id);
  };
  return (
    <div ref={box} className="relative">
      <button type="button" className={`${button} relative px-2 py-1 text-ink-2 hover:text-ink focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-ink-2 ${open ? "bg-here" : ""}`} aria-label="Documents" aria-description={notification} title="Documents" aria-expanded={open} aria-haspopup="true" data-testid="visuals-button" onClick={() => setOpen((o) => !o)}>
        <FileIcon size={16} />
        {notification && (
          <StateMark mark="needs" className="absolute -right-1 -top-1" label={notification} />
        )}
      </button>
      {open && (
        <div className={`${panel} absolute right-0 top-full z-20 mt-1 flex max-h-[60vh] w-80 flex-col gap-px overflow-y-auto overscroll-contain p-1`} role="group" aria-label="Docs" data-testid="visuals-panel" data-popover>
          {holding && <Holding v={holding} onPick={pick} />}
          {!read && !failed && <p role="status" className="px-s1 py-1 text-xs text-ink-3">Loading docs…</p>}
          {!read && failed && (
            <div className="flex items-center justify-between gap-s1 px-s1 py-1 text-xs text-ink-3">
              <p role="alert">Couldn't load the docs.</p>
              <button type="button" className={`${button} px-2 py-0.5 text-xs`} onClick={onRetry}>Try again</button>
            </div>
          )}
          {read && pending.length === 0 && !holding && <p className="px-s1 py-1 text-xs text-ink-3">Nothing waits on you here.</p>}
          {pending.map((v) => (
            <Row key={v.id} v={v} onPick={pick} />
          ))}
          {done.length > 0 && (
            <>
              <button type="button" className="flex items-center gap-1 rounded-md px-s1 py-1 text-left text-[11.5px] text-ink-3 hover:bg-surface-2 hover:text-ink" aria-expanded={foldOpen} data-testid="visuals-decided" onClick={() => setFoldOpen((f) => !f)}>
                <span aria-hidden>{foldOpen ? "▾" : "▸"}</span>
                Decided · {done.length}
              </button>
              {foldOpen && done.map((v) => <Row key={v.id} v={v} onPick={pick} />)}
            </>
          )}
        </div>
      )}
    </div>
  );
}

/* The plan that holds a session's queued tasks: pinned first, one click opens it. */
function Holding({ v, onPick }: { v: VisualDTO; onPick(id: string): void }) {
  const n = v.holding ?? 0;
  return (
    <button type="button" className="mb-1 flex min-w-0 flex-col gap-0.5 rounded-md bg-here-block px-s1 py-1.5 text-left hover:bg-here" data-testid={`visual-holding-${v.id}`} onClick={() => onPick(v.id)}>
      <span className="flex items-center justify-between gap-s1">
        <span className="px-1.5 text-[11px] font-medium text-ink">Holding {n} {n === 1 ? "task" : "tasks"}</span>
        <span className="text-[11px] text-ink-2">{formatAge(Math.max(0, Date.now() / 1000 - v.created_at))}</span>
      </span>
      <span className="truncate text-sm font-semibold text-ink">{v.title}</span>
      <span className="text-xs text-ink-2">The tasks start when you approve it.</span>
    </button>
  );
}

function Row({ v, onPick }: { v: VisualDTO; onPick(id: string): void }) {
  const picked = v.answer && v.options?.find((o) => o.id === v.answer!.option);
  return (
    <button type="button" className="flex min-w-0 items-start gap-s1 rounded-md px-s1 py-1 text-left hover:bg-surface-2" data-testid={`visual-row-${v.id}`} onClick={() => onPick(v.id)}>
      <span className="mt-[7px] flex w-1.5 shrink-0">{v.unread && <StateMark mark="needs" shape="dot" className="size-1.5!" />}</span>
      <span className="flex min-w-0 flex-1 flex-col">
        <span className={`truncate text-sm ${v.unread ? "text-ink" : "text-ink-2"}`}>{v.title}</span>
        <span className="truncate text-xs text-ink-3">
          <VisualAuthor visual={v} showAvatar={false} /> · {formatAge(Math.max(0, Date.now() / 1000 - v.created_at))}
          {picked && ` · ${picked.label}`}
          {v.answered_in_chat && " · answered in chat"}
          {v.kept && " · kept"}
        </span>
      </span>
    </button>
  );
}
