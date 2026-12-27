/* History of a kept doc: the right-hand panel a plan's History uses, one row per version with a
   picture of its page. Up and down step through the versions that can be opened. */

import { useEffect, useRef, useState, type RefObject } from "react";
import type { KeptVisualVersion } from "../../api/client";
import type { KeptVisualsClient } from "../Session/Visuals/client";
import { HistoryPanel } from "../Session/Visuals/DocHistory";
import { inertSource } from "../Session/Visuals/frame";

const thisYear = (date: Date) => date.getFullYear() === new Date().getFullYear();
const dayLabel = (date: Date) => {
  const yesterday = new Date();
  yesterday.setDate(yesterday.getDate() - 1);
  if (date.toDateString() === new Date().toDateString()) return "Today";
  if (date.toDateString() === yesterday.toDateString()) return "Yesterday";
  return date.toLocaleDateString([], { weekday: "short", month: "short", day: "numeric", year: thisYear(date) ? undefined : "numeric" });
};
export const longDay = (at: number) => {
  const date = new Date(at * 1000);
  return date.toLocaleDateString([], { weekday: "long", month: "long", day: "numeric", year: thisYear(date) ? undefined : "numeric" });
};

/* The engine names a version's author by its agent; every agent is brindle to the person. */
function who(by: string | null) {
  if (!by) return "Unknown author";
  if (by === "person") return "You";
  if (by === "supervisor" || /^[0-9a-f]{8}$/.test(by)) return "brindle";
  return by.replace(/^teammate:/, "");
}

/* A page as its picture draws it: frame.tsx's inert document, or null where there is nothing to
   draw (a page its own scripts would have filled). */
function picture(html: string): string | null {
  const { source, empty } = inertSource(html);
  if (empty) return null;
  if (!/<script/i.test(html)) return source;
  const { body } = new DOMParser().parseFromString(source, "text/html");
  for (const style of body.querySelectorAll("style")) style.remove();
  return body.textContent?.trim() || body.querySelector("img[src], svg > *") ? source : null;
}

type Queue = (job: () => Promise<unknown>) => () => void;

/* Run at most `limit` jobs at a time, in order. Answers each job's cancel, for one not yet begun. */
function queue(limit: number): Queue {
  const waiting: (() => Promise<unknown>)[] = [];
  let running = 0;
  const next = () => {
    const job = running < limit ? waiting.shift() : undefined;
    if (!job) return;
    running++;
    void job().finally(() => { running--; next(); });
  };
  return (job) => {
    waiting.push(job);
    next();
    return () => {
      const at = waiting.indexOf(job);
      if (at >= 0) waiting.splice(at, 1);
    };
  };
}

/* A row's picture: read once the row is on screen, dropped once it is far away, so a long history
   of large pages holds only the few near view. */
function Picture({ client, id, rev, load, root }: { client: KeptVisualsClient; id: string; rev?: number; load: Queue; root: RefObject<HTMLDivElement | null> }) {
  const box = useRef<HTMLSpanElement>(null);
  const [page, setPage] = useState<string | null>(null);
  useEffect(() => {
    const element = box.current!;
    // The read this row has asked for. The observers queue and cancel it themselves, so a slot
    // that frees before React renders can't start one the row has already given up.
    type Read = { begun: boolean; cancel(): void };
    let read: Read | null = null;
    // disconnect() still delivers a record already queued: a row that is gone asks for nothing.
    let gone = false;
    const drop = () => { read?.cancel(); read = null; setPage(null); };
    const want = () => {
      if (gone || read) return;
      const mine: Read = { begun: false, cancel: () => {} };
      read = mine;
      mine.cancel = load(() => {
        mine.begun = true;
        return client.keptVisualPage(id, rev).then(html => { if (read === mine) setPage(picture(html)); }).catch(() => undefined);
      });
    };
    // Off screen with its read still waiting, the row gives up its turn.
    const seen = new IntersectionObserver(entries => {
      if (entries.at(-1)!.isIntersecting) want();
      else if (read && !read.begun) drop();
    }, { root: root.current });
    const near = new IntersectionObserver(entries => { if (!entries.at(-1)!.isIntersecting) drop(); }, { root: root.current, rootMargin: "400px 0px" });
    seen.observe(element);
    near.observe(element);
    return () => { gone = true; seen.disconnect(); near.disconnect(); drop(); };
  }, [client, id, rev, load, root]);
  return <span ref={box} aria-hidden data-testid="kept-picture"
    className="pointer-events-none block h-[72px] w-28 shrink-0 overflow-hidden rounded-[3px] bg-canvas ring-1 ring-line group-aria-pressed:ring-line-strong">
    {page && <iframe className="h-[643px] w-[1000px] origin-top-left border-0" style={{ transform: "scale(0.112)" }}
      sandbox="" tabIndex={-1} aria-hidden inert title="" srcDoc={page} />}
  </span>;
}

export function KeptHistory({ client, id, versions, selected, currentRev, generation, onSelect, onStep }: {
  client: KeptVisualsClient; id: string;
  /* Newest first. */
  versions: KeptVisualVersion[];
  selected?: number;
  currentRev?: number;
  generation: number;
  onSelect(rev: number): void;
  onStep(dir: "up" | "down"): void;
}) {
  const scroll = useRef<HTMLDivElement>(null);
  const [load] = useState(() => queue(3));
  const step = useRef(onStep);
  step.current = onStep;
  useEffect(() => {
    const arrows = (event: KeyboardEvent) => {
      if (event.defaultPrevented || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return;
      if (event.key !== "ArrowUp" && event.key !== "ArrowDown") return;
      if (event.target instanceof HTMLElement && event.target.closest("input, textarea, select, [contenteditable]:not([contenteditable='false'])")) return;
      event.preventDefault();
      step.current(event.key === "ArrowUp" ? "up" : "down");
    };
    window.addEventListener("keydown", arrows);
    return () => window.removeEventListener("keydown", arrows);
  }, []);
  useEffect(() => {
    const row = scroll.current?.querySelector<HTMLButtonElement>("button[aria-pressed=true]");
    row?.scrollIntoView?.({ block: "nearest" });
    // A row that had the focus hands it on, so its ring doesn't stay behind.
    if (scroll.current?.contains(document.activeElement)) row?.focus({ preventScroll: true });
  }, [selected]);
  const latest = versions[0]?.rev;
  return <HistoryPanel>
    <div className="mx-5 flex items-center justify-between border-b border-line py-3.5 text-[13.5px] text-ink">
      <span>{versions.length} {versions.length === 1 ? "version" : "versions"}</span>
      <span className="flex items-center gap-1 text-[13px] text-ink-2">
        <span className="mr-1.5">Step with</span>
        {["↑", "↓"].map(key => <kbd key={key} className="min-w-[18px] rounded-[3px] border border-line-strong px-1 text-center font-mono text-[10px] leading-4">{key}</kbd>)}
      </span>
    </div>
    <div ref={scroll} className="min-h-0 overflow-y-auto" data-testid="history-scroll">
      <ol aria-label="Versions" className="m-0 flex list-none flex-col gap-0.5 p-2">
        {versions.map(({ rev, at, by, saved }) => {
          const date = at == null ? null : new Date(at * 1000);
          const current = rev === currentRev;
          const under = [who(by), current && (rev === latest ? "Latest" : "Current"), !saved && "Not saved"].filter(Boolean).join(" · ");
          return <li key={rev} data-revision={rev}>
            <button type="button" disabled={!saved} aria-pressed={rev === selected} onClick={() => onSelect(rev)}
              className="group flex w-full cursor-pointer items-start gap-3.5 rounded border-0 bg-transparent px-2.5 py-2 text-left text-ink-2 hover:bg-surface-2 disabled:cursor-default disabled:text-ink-3 disabled:hover:bg-transparent aria-pressed:bg-here">
              {saved ? <Picture key={current ? generation : "archive"} client={client} id={id}
                rev={current ? undefined : rev} load={load} root={scroll} />
                : <span aria-hidden className="block h-[72px] w-28 shrink-0 rounded-[3px] ring-1 ring-line" />}
              <span className="min-w-0 flex-1 pt-3 text-[13.5px] leading-[22px]">
                <span className="flex justify-between gap-2">
                  <span className={saved ? "font-medium text-ink" : ""}>{date ? dayLabel(date) : "Date unknown"}</span>
                  {date && <time className="shrink-0 text-[12.5px] text-ink-3" title={date.toLocaleString()}>{date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}</time>}
                </span>
                <span className="block truncate">{under}</span>
              </span>
            </button>
          </li>;
        })}
      </ol>
    </div>
  </HistoryPanel>;
}
