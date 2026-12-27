import { useId, type ReactNode } from "react";
import { button, label } from "../../../components/ui";
import type { HistoryEvent } from "./DocHistory";

function revisionCount(events: HistoryEvent[]): string {
  const count = events.filter((event) => event.kind === "revision").length;
  return `${count} ${count === 1 ? "revision" : "revisions"}`;
}

const dayOf = (date: Date) => date.toDateString();
const timeOf = (date: Date) => date.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });

export function HistoryPage({ title, onBack, events, latest, selected, onSelect, keptReader }: {
  title: string;
  onBack(): void;
  events: HistoryEvent[] | null;
  latest: number;
  selected?: HistoryEvent;
  onSelect(rev: number): void;
  keptReader: ReactNode;
}) {
  const headingId = useId();
  const today = new Date();
  const yesterday = new Date(today);
  yesterday.setDate(today.getDate() - 1);
  const dayLabel = (date: Date) => dayOf(date) === dayOf(today) ? "Today"
    : dayOf(date) === dayOf(yesterday) ? "Yesterday"
    : date.toLocaleDateString([], { month: "long", day: "numeric", year: "numeric" });
  const groups = new Map<string, { date: Date; items: HistoryEvent[] }>();
  for (const event of events ?? []) {
    const date = new Date(event.at * 1000);
    const day = dayOf(date);
    const group = groups.get(day);
    if (group) group.items.push(event);
    else groups.set(day, { date, items: [event] });
  }
  const selectedRev = selected?.rev;
  return (
    <section aria-labelledby={headingId} className="@container/history flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
      <header className="flex shrink-0 flex-wrap items-end justify-between gap-3 border-b border-line px-5 py-5 @min-[900px]/history:px-14 @min-[900px]/history:py-8">
        <div className="min-w-0">
          <h1 id={headingId} className="m-0 font-serif text-[28px] font-semibold text-ink">History</h1>
          <p className="mt-1 break-words text-sm text-ink-2">
            {title}{events && ` · ${revisionCount(events)}`}
          </p>
        </div>
        <button type="button" className={button} onClick={onBack} autoFocus>Back to the doc</button>
      </header>
      <div className="grid min-h-0 flex-1 grid-rows-[minmax(0,2fr)_minmax(0,3fr)] @min-[700px]/history:grid-cols-[minmax(260px,27%)_minmax(0,1fr)] @min-[700px]/history:grid-rows-1 @min-[1250px]/history:grid-cols-[380px_minmax(0,1fr)]">
        <div aria-label="Revision history" role="region" className="min-h-0 overflow-y-auto border-b border-line bg-canvas-2 p-3.5 @min-[700px]/history:border-b-0 @min-[700px]/history:border-r">
          {!events ? <p role="status" className="text-sm text-ink-3">Loading history…</p>
            : !events.length && <p className="text-sm text-ink-3">Nothing has happened to this plan yet.</p>}
          {[...groups].map(([day, { date, items }]) => <section key={day} className="mb-2" aria-label={dayLabel(date)}>
            <h2 className={`${label} mb-1 text-[11px]`}>{dayLabel(date)}</h2>
            <ol className="m-0 list-none p-0">
              {items.map((event) => {
                const time = timeOf(new Date(event.at * 1000));
                const rev = event.rev;
                return <li key={event.id} data-kind={event.kind} data-revision={rev}>
                  {rev == null ? (
                    <p className="my-0 py-2 pl-9 pr-2 text-xs text-ink-3">
                      {event.lead}<span className="font-medium text-ink">{event.lead && event.who === "You" ? "you" : event.who}</span>{`${event.what ? ` ${event.what}` : ""} · ${[time, event.detail].filter(Boolean).join(" · ")}`}
                    </p>
                  ) : (
                    <button type="button" disabled={event.saved === false} aria-pressed={rev === selectedRev} onClick={() => onSelect(rev)}
                      className="grid w-full cursor-pointer grid-cols-[3rem_minmax(0,1fr)] items-baseline rounded border-0 bg-transparent px-2 py-2.5 text-left hover:bg-surface-2 aria-pressed:bg-here aria-pressed:font-medium">
                      <span className="font-mono text-xs text-ink-2">{`rev ${rev}`}</span>
                      <span className="truncate text-sm text-ink" title={event.who}>{event.who}</span>
                      <span className="col-start-2 truncate text-xs text-ink-2">
                        {time}{rev === latest && " · Current"}{event.saved === false && " · Not saved"}
                      </span>
                    </button>
                  )}
                </li>;
              })}
            </ol>
          </section>)}
        </div>
        {keptReader}
      </div>
    </section>
  );
}
