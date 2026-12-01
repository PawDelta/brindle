import type { ReactNode } from "react";
import { ReaderBar } from "./DocBar";

export function PlanLoading({ lead, title, version, actions }: {
  lead: ReactNode;
  title?: string;
  version?: number;
  actions?: ReactNode;
}) {
  return <>
    <ReaderBar lead={lead} title={title} version={version === undefined ? undefined
      : <span className="whitespace-nowrap px-[9px] text-xs text-ink-3" data-testid="plan-rev">{`rev ${version}`}</span>} actions={actions} />
    {/* The section IDs that choose the reader layout arrive with the content. */}
    <div className="grid min-h-0 flex-1 place-items-center bg-canvas" data-layout="pending">
      <p role="status" className="text-sm text-ink-3">Loading plan…</p>
    </div>
  </>;
}
