import type { ReactNode } from "react";
import { PageHeader } from "../../components/PageHeader";
import { PenIcon } from "../icons";
import { button, CARD, main, PAGE_HEAD, SectionHead } from "../parts";
import { firstTime, KIND_LABEL, KindIcon, Marks } from "./CalendarView";
import { dayLabel } from "./dates";
import type { CalPost } from "./types";

/* Drafts: posts saved but not scheduled, soonest first. A row, or its Edit, opens the draft in Write a post. */

export function DraftsView({ posts, onOpen, onWrite, starters }: {
  posts: CalPost[]; onOpen(id: string): void; onWrite(): void; starters?: ReactNode;
}) {
  const drafts = posts.filter((p) => p.status === "draft").sort((a, b) => `${a.date} ${firstTime(a)}`.localeCompare(`${b.date} ${firstTime(b)}`));
  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <div className={PAGE_HEAD}>
        <PageHeader title="Drafts">
          <button type="button" className={main} onClick={onWrite}>
            <PenIcon size={14} />
            Write a post
          </button>
        </PageHeader>
      </div>
      <div className="min-h-0 flex-1 overflow-y-auto px-10 pb-s4 pt-2">
        <div className="pb-3">
          <SectionHead count={drafts.length}>Saved</SectionHead>
        </div>
        {drafts.length === 0 ? (
          <div data-empty className={`${CARD} flex flex-col items-start gap-3 px-6 py-6 text-sm text-ink-2`}>
            <p>Nothing saved yet. Save a post as a draft and it waits here until you're ready.</p>
            <button type="button" className={button} onClick={onWrite}>
              <PenIcon size={14} />
              Write a post
            </button>
          </div>
        ) : (
          <ul aria-label="Saved drafts" className={`${CARD} space-y-0.5 p-2`}>
            {drafts.map((p) => (
              <li key={p.id} className="flex items-center gap-3 pr-2">
                <button type="button" onClick={() => onOpen(p.id)} className="grid min-w-0 flex-1 grid-cols-[104px_minmax(0,1fr)_auto] items-center gap-x-4 rounded-2xl px-4 py-3.5 text-left hover:bg-[var(--m-hover)]">
                  <span className="flex flex-col gap-0.5">
                    <span className="text-sm text-ink">{dayLabel(p.date)}</span>
                    <span className="flex items-center gap-1.5 whitespace-nowrap text-xs text-ink-3">
                      <KindIcon kind={p.kind} />
                      {KIND_LABEL[p.kind]}
                    </span>
                  </span>
                  <span className="min-w-0">
                    <span id={`draft-${p.id}`} className="block truncate text-sm font-medium leading-5">{p.title}</span>
                    <span className="block truncate text-[13px] leading-[19px] text-ink-2">{p.summary}</span>
                  </span>
                  <Marks post={p} />
                </button>
                <button type="button" aria-describedby={`draft-${p.id}`} onClick={() => onOpen(p.id)} className={`${button} shrink-0`}>
                  <PenIcon size={14} />
                  Edit
                </button>
              </li>
            ))}
          </ul>
        )}
        {starters}
      </div>
    </div>
  );
}
