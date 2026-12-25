import { useContext, useId, useLayoutEffect, useState, type ReactNode } from "react";
import type { Plan, TrackerLink } from "../../../api/client";
import { StateMark } from "../../../components/StateMark";
import { pickedAfterHint, signOffText, type SignOffRow } from "./DocReview";
import { Avatar } from "./PlanCards";
import { PendingNote, PlanDelivery } from "./PlanDelivery";
import { WorkItemChip } from "./WorkPanel";

const heading = "flex justify-between text-[11px] uppercase font-semibold tracking-[0.08em] text-ink-2";
export const railIconButton = "inline-flex size-7 shrink-0 items-center justify-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink";

export function QueuedItems({ plan }: { plan: Plan }) {
  const items = useContext(PlanDelivery).filter(item => item.state === "waiting" || item.state === "sending");
  const title = useId();
  if (!items.length) return null;
  return <section aria-labelledby={title} className="grid gap-2 text-xs text-ink-3" data-testid="rail-queue">
    <h3 id={title} className={heading} data-queue-count={items.length}>Waiting to send <small className="font-normal">{items.length}</small></h3>
    {items.map(item => {
      if (item.tail === "/comments" || item.tail === "/suggestions") return <PendingNote key={item.client_id} item={item} grouped />;
      const decision = plan.decisions.find(d => d.id === item.body.decision);
      const option = decision?.options.find(o => o.id === item.body.option);
      return <div key={item.client_id} data-state={item.state}>
        {item.tail === "/sign-offs" ? "Approval" : [decision?.title, option?.label].filter(Boolean).join(" · ") || "Decision"}
      </div>;
    })}
  </section>;
}

/* Below `fold` px across, the review leaves its column for a few lines under the title. */
export function useRailWidth(fold = 900, relativeTo: "host" | "window" = "host") {
  const [host, setHost] = useState<HTMLDivElement | null>(null);
  const [folded, setFolded] = useState(false);
  useLayoutEffect(() => {
    const measure = (width: number) => setFolded(width > 0 && width < fold);
    if (relativeTo === "window") {
      const resize = () => measure(window.innerWidth);
      resize();
      window.addEventListener("resize", resize);
      return () => window.removeEventListener("resize", resize);
    }
    if (!host) return;
    measure(host.clientWidth);
    if (typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(([entry]) => measure(entry?.contentRect.width ?? host.clientWidth));
    watch.observe(host);
    return () => watch.disconnect();
  }, [host, fold, relativeTo]);
  return { setHost, folded };
}

/* The rail's shell: a column on the right, or under the page when folded. The plan review's rail and a
   chat thread (Chat/ThreadPanel.tsx) sit in it. */
export function RailShell({ label, testId, folded, children, railStyle = "w-[304px]", replaceWhenFolded = false }: {
  label: string; testId: string; folded: boolean; children: ReactNode; railStyle?: string; replaceWhenFolded?: boolean;
}) {
  const layout = replaceWhenFolded ? "min-h-0 min-w-0 flex-1" : "shrink-0 border-t border-line";
  return <aside aria-label={label} data-testid={testId} data-folded={folded}
    className={`flex flex-col ${folded ? layout : `min-h-0 shrink-0 border-l border-line ${railStyle}`}`}>
    {children}
  </aside>;
}

export function ReviewRail({ children, sheet, plan, settled, chosen, jump, workItem, folded }: {
  children: ReactNode; sheet: ReactNode; plan: Plan; settled(d: Plan["decisions"][number]): boolean;
  jump(id: string): void; folded: boolean;
  workItem?: Pick<TrackerLink, "display" | "title" | "state" | "done" | "stale"> | null;
  chosen(d: Plan["decisions"][number]): string | null;
}) {
  const picks = plan.decisions.map(settled);
  const workTitle = workItem?.title?.trim();
  return <RailShell label="Review" testId="review-rail" folded={folded}>
    {!folded && <div className="grid min-h-0 flex-1 content-start gap-[22px] overflow-auto px-4 pb-5 pt-[30px] text-[12.5px] text-ink-2">
      <section className="grid gap-2"><h3 className={heading}>Decisions <small className="font-normal normal-case">{picks.filter(Boolean).length} of {picks.length} decided</small></h3>{plan.decisions.map(d =>
        <button key={d.id} type="button" className="grid grid-cols-[14px_1fr] gap-x-1 text-left hover:underline" aria-description={settled(d) ? "Decided" : "Pending"} onClick={() => jump(d.id)}>
          <StateMark mark={settled(d) ? "done" : "waiting"} className="mt-1" /> {d.title}
          {settled(d) && <small className="col-start-2 text-ink-3">{d.options.find(o => o.id === chosen(d))?.label}</small>}</button>)}</section>
      {sheet}
      {workItem && <section className="grid gap-1">
        <h3 className={heading}>Work item</h3>
        <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
          {workTitle && workTitle !== workItem.display && <span className="min-w-0 [overflow-wrap:anywhere]">{workTitle}</span>}
          <WorkItemChip item={workItem} />
        </div>
      </section>}
      <QueuedItems plan={plan} />
    </div>}
    {folded && <div className="max-h-24 overflow-auto px-4"><QueuedItems plan={plan} /></div>}
    {children}
  </RailShell>;
}

/* The planning doc's left column (the owner's layout, plan-owner-polish): decisions and
   the work item at its top, the approvals at its foot, ending in who the build waits on, level with
   the bar. It and the bar are one tone, an L around the page. Two sizes: 12.5px for what a row is,
   11px for headings and the lines under them. */
const under = "text-[11px] leading-[1.45] text-ink-2";
export const BAR = "min-h-12";

export function PlanLeftFrame({ children, loading }: { children: ReactNode; loading?: boolean }) {
  return <div data-testid={loading ? undefined : "plan-left"} className="col-start-1 row-span-2 row-start-1 flex min-h-0 min-w-0 flex-col bg-canvas-2 font-sans text-[12.5px] leading-[1.45] text-ink">
    {children}
  </div>;
}

export function PlanLeft({ plan, settled, chosen, jump, rows, version, summary, approvedWork, workItem }: {
  plan: Plan; settled(d: Plan["decisions"][number]): boolean; chosen(d: Plan["decisions"][number]): string | null; jump(id: string): void;
  rows: SignOffRow[];
  /* "rev 2" or "version 3". */
  version: string;
  /* "Waiting on Maya · 1 of 2 required": the column's last line, beside the bar's sentence. */
  summary: ReactNode;
  approvedWork?: ReactNode;
  workItem?: Pick<TrackerLink, "display" | "title" | "state" | "done" | "stale"> | null;
}) {
  const picks = plan.decisions.map(settled);
  const workTitle = workItem?.title?.trim();
  return (
    <PlanLeftFrame>
      <div className="grid min-h-0 flex-1 grid-cols-1 content-start gap-[22px] overflow-auto pb-5 pl-[22px] pr-4 pt-[30px]">
        <section className="grid gap-2" data-testid="plan-left-decisions">
          <h3 className={heading}>Decisions <span className="font-normal normal-case tracking-normal">{picks.filter(Boolean).length} of {picks.length} decided</span></h3>
          {plan.decisions.map(d => (
            <button key={d.id} type="button" className="grid cursor-pointer grid-cols-[14px_1fr] gap-x-1 text-left hover:underline" aria-description={settled(d) ? "Decided" : "Pending"} onClick={() => jump(d.id)}>
              <StateMark mark={settled(d) ? "done" : "waiting"} className="mt-1" />
              <span>{d.title}</span>
              {settled(d) && <span className={`col-start-2 ${under}`}>{d.options.find(o => o.id === chosen(d))?.label}{d.votes?.[chosen(d) ?? ""]?.includes("person") && <> <span className="whitespace-nowrap">· My pick</span></>}</span>}
            </button>
          ))}
        </section>
        {workItem && (
          <section className="grid gap-1.5">
            <h3 className={heading}>Work item</h3>
            <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1">
              {workTitle && workTitle !== workItem.display && <span className="min-w-0 [overflow-wrap:anywhere]">{workTitle}</span>}
              <WorkItemChip item={workItem} />
            </div>
          </section>
        )}
        {approvedWork}
        <QueuedItems plan={plan} />
      </div>
      <section className="grid max-h-[60%] shrink-0 content-start gap-2 overflow-y-auto pb-1.5 pl-[22px] pr-4 pt-4" data-testid="plan-signoffs">
        <h3 className={heading}>{`Approvals on ${version}`}</h3>
        {rows.length === 0 && <span className={under}>Nobody has been asked to approve yet.</span>}
        {(["required", "optional"] as const).map(group => {
          const mine = rows.filter(r => r.required === (group === "required"));
          return mine.length > 0 && (
            <div key={group} data-group={group} className="grid gap-2">
              <div className={under}><b className="font-semibold text-ink">{group === "required" ? "Required" : "Optional"}</b> · {group === "required" ? "the build waits for them" : "recorded, never hold the build"}</div>
              {mine.map(r => (
                <span key={r.key} className="flex items-center gap-2" title={pickedAfterHint(r)} data-testid={`signoff-${r.key}`} data-state={r.state} data-sign-off={r.required ? "required" : "optional"} data-picked-after={r.pickedAfter || undefined}>
                  <Avatar who={r.who} />
                  <span className="min-w-0 flex-1 truncate font-medium">{r.name}</span>
                  <span className={`min-w-0 max-w-[50%] text-right [overflow-wrap:anywhere] ${r.state === "signed" ? "text-pass" : r.state === "changes" ? "text-ink" : "text-ink-2"}`}>
                    {signOffText(r)}
                  </span>
                </span>
              ))}
            </div>
          );
        })}
      </section>
      <p className={`m-0 flex ${BAR} shrink-0 items-center pl-[22px] pr-4`} data-testid="approvals-summary">{summary}</p>
    </PlanLeftFrame>
  );
}

/* The bar's height as drawn (it grows when its line wraps or notes stack over it), so the page can
   end that far above it. 0 until measured. */
export function useBarHeight() {
  const [bar, setBar] = useState<HTMLDivElement | null>(null);
  const [height, setHeight] = useState(0);
  useLayoutEffect(() => {
    if (!bar) return;
    setHeight(bar.offsetHeight);
    if (typeof ResizeObserver === "undefined") return;
    const watch = new ResizeObserver(() => setHeight(bar.offsetHeight));
    watch.observe(bar);
    return () => watch.disconnect();
  }, [bar]);
  return { setBar, height };
}

/* The planning doc's one bar: the next step in words and its buttons, from the left column's right
   edge to the window's, in the column's tone. `panel` (Request changes' note) opens over it. */
export function PlanBar({ loading, folded, panel, barRef, children }: {
  loading?: boolean; folded: boolean; panel?: ReactNode; barRef?(el: HTMLDivElement | null): void; children: ReactNode;
}) {
  return (
    <div ref={barRef} data-testid={loading ? undefined : "plan-bar"} data-folded={folded}
      className={`@container/plan-footer relative flex min-w-0 shrink-0 flex-col bg-canvas-2 font-sans shadow-[inset_0_1px_var(--line)] ${folded ? "" : "col-start-2 row-start-2"}`}>
      {panel && (
        <div role="dialog" aria-label="Request changes" data-testid="request-changes-panel"
          className="absolute bottom-[calc(100%+8px)] right-5 z-30 w-[340px] max-w-[calc(100%-40px)] rounded-md border border-line-strong bg-canvas p-3.5 text-[12.5px] text-ink-2 shadow-lg">
          {panel}
        </div>
      )}
      {children}
    </div>
  );
}
