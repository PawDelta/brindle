import type { CSSProperties, ReactNode } from "react";
import { quiet } from "../../../components/ui";
import { ReaderBar, useCommentsHidden } from "./DocBar";
import { BAR, PlanBar, PlanLeftFrame, useRailWidth } from "./ReviewRail";

export const PLANNING_DOC_FOLD = 1040;
export const planPageClass = "px-14 pb-12 pt-12 @max-[900px]:pl-12 @max-[900px]:pr-5 max-[900px]:pt-8";
export const planMarginClass = "w-[clamp(140px,26cqw,248px)] shrink-0 @max-[900px]:w-[clamp(140px,26cqw,208px)]";
export const planFooterClass = `flex ${BAR} shrink-0 flex-wrap items-center justify-end gap-x-4 gap-y-1 py-2 pl-6 pr-5`;
export const planFooterStatusClass = "grid min-w-0 gap-px [&>span]:truncate";
export const planPageColumns = (commentsHidden: boolean) => `mx-auto flex max-w-[948px] ${commentsHidden ? "" : "gap-7 @max-[900px]:gap-6"}`;
export const planTextColumn = (commentsHidden: boolean) => `min-w-0 flex-1 font-serif text-[15.5px] leading-[1.68] text-ink-2 ${commentsHidden ? "" : "[&_[data-wide]]:mr-[calc(-1*var(--margin-run,0px))]"}`;
export const planTextMeasure = (commentsHidden: boolean) => ({ "--measure": commentsHidden ? "86ch" : "78ch" } as CSSProperties);
export const planScrollPane = (folded: boolean) => `@container relative min-h-0 min-w-0 flex-1 overflow-auto ${folded ? "" : "border-l border-line"}`;
export const planBodyClass = (folded: boolean) => `flex min-h-0 min-w-0 ${folded ? "flex-1" : "col-start-2 row-start-1"}`;

/* The left column and the bar form an L around the page. At narrow widths the left column
   folds into the document and the bar spans the full width. */
export function PlanningDocFrame({ setHost, folded, loading, children }: {
  setHost(el: HTMLDivElement | null): void;
  folded: boolean;
  loading?: boolean;
  children: ReactNode;
}) {
  return <div ref={setHost} data-layout="planning-doc" data-testid={loading ? undefined : "plan-design-doc"} data-folded={folded}
    className={folded ? "flex min-h-0 flex-1 flex-col bg-canvas" : "grid min-h-0 flex-1 grid-cols-[272px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)_auto] bg-canvas"}>
    {children}
  </div>;
}

const placeholder = "block rounded bg-surface-2";

export function PlanFooterRow({ status, children, stacked = false }: { status: ReactNode; children?: ReactNode; stacked?: boolean }) {
  return (
    <div className={`grid w-full min-w-0 grid-cols-[minmax(0,1fr)] items-center gap-x-4 gap-y-1 ${stacked ? "" : "@min-[460px]/plan-footer:grid-cols-[minmax(0,1fr)_auto]"}`}>
      <div className="flex h-5 min-w-0 items-center [&>*]:min-w-0 @min-[460px]/plan-footer:justify-end">{status}</div>
      <div className="flex min-h-7 items-center justify-end gap-2">{children}</div>
    </div>
  );
}

export function PlanLoading({ lead, title, version, history, actions }: {
  lead: ReactNode;
  title?: string;
  version?: number;
  history?: boolean;
  actions?: ReactNode;
}) {
  const { setHost, folded } = useRailWidth(PLANNING_DOC_FOLD);
  const [commentsHidden] = useCommentsHidden();
  const versionLabel = version === undefined ? "rev 1" : `rev ${version}`;
  const versionSlot = history
    ? <span className={`${quiet} px-[9px] text-xs !cursor-default !text-ink-3`}>History</span>
    : <span className="whitespace-nowrap px-[9px] text-xs text-ink-3">{versionLabel}</span>;
  return <>
    <ReaderBar planningDoc lead={lead} title={title} pendingSections version={version === undefined
      ? <span aria-hidden className="invisible">{versionSlot}</span>
      : <span data-testid="plan-rev">{versionSlot}</span>}
      comments={<span aria-hidden className={`${placeholder} h-7 w-7`} />}
      modes={{ current: "viewing", picker: <span aria-hidden className={`${placeholder} h-7 w-[72px]`} /> }}
      share={<span aria-hidden className={`${placeholder} size-7`} />} actions={actions} />
    <span role="status" className="sr-only">Loading plan…</span>
    <PlanningDocFrame setHost={setHost} folded={folded} loading>
      {!folded && <PlanLeftFrame loading>
        <div aria-hidden className="grid gap-3 pb-5 pl-[22px] pr-4 pt-[30px]">
          <span className={`${placeholder} h-3 w-24`} />
          <span className={`${placeholder} h-3 w-3/4`} />
          <span className={`${placeholder} h-3 w-2/3`} />
        </div>
      </PlanLeftFrame>}
      <div className={planBodyClass(folded)}>
        <div className={planScrollPane(folded)} aria-busy="true">
          <article aria-hidden className={planPageClass}>
            <div className={planPageColumns(commentsHidden)}>
              <div className={planTextColumn(commentsHidden)} style={planTextMeasure(commentsHidden)}>
                <span className={`${placeholder} h-9 w-3/4`} />
                <span className={`${placeholder} mt-3.5 h-3 w-32`} />
                {folded && <div className="my-3 grid gap-1 border-y border-line py-2">
                  <span className={`${placeholder} h-3 w-24`} />
                  <span className={`${placeholder} h-3 w-32`} />
                  <span className={`${placeholder} h-3 w-40`} />
                </div>}
                <div className="mt-[26px] grid gap-2.5">
                  <span className={`${placeholder} h-4 w-full max-w-[var(--measure)]`} />
                  <span className={`${placeholder} h-4 w-4/5 max-w-[var(--measure)]`} />
                </div>
                <div className="mt-[46px] grid gap-3.5 border-t border-line pt-7">
                  <span className={`${placeholder} h-5 w-40 max-w-full`} />
                  <span className={`${placeholder} h-3.5 w-full max-w-[var(--measure)]`} />
                </div>
              </div>
              {!commentsHidden && <div className={planMarginClass} />}
            </div>
          </article>
        </div>
      </div>
      <PlanBar folded={folded} loading>
        <footer className={planFooterClass}>
          <PlanFooterRow status={<span aria-hidden className={`${placeholder} h-3 w-28`} />}>
            <span aria-hidden className={`${placeholder} h-7 w-20`} />
            <span aria-hidden className={`${placeholder} h-7 w-16`} />
          </PlanFooterRow>
        </footer>
      </PlanBar>
    </PlanningDocFrame>
  </>;
}
