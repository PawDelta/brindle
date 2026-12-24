import type { ReactElement } from "react";
import type { AnalysisDoc } from "../../api/client";
import { ArrowLeftIcon } from "../../components/icons";
import { RailShell } from "../Session/Visuals/ReviewRail";
import { PlanDetail } from "./PlanDetail";

interface PlansPanelProps {
  folded: boolean;
  onClose(): void;
  opened?: { plan: Pick<AnalysisDoc, "title">; onBack(): void };
}

export function PlansPanel({ folded, onClose, opened }: PlansPanelProps): ReactElement {
  return (
    <RailShell label="Plans" testId="plans-panel" folded={folded} replaceWhenFolded railStyle="w-[360px] bg-canvas-2">
      {opened ? <PlanDetail plan={opened.plan} onBack={opened.onBack} /> : (
        <header className="flex min-h-[52px] shrink-0 items-center gap-2 border-b border-line px-5">
          {folded && (
            <button type="button" className="inline-flex size-7 items-center justify-center rounded-md hover:bg-surface-2"
              aria-label="Back to conversation" onClick={onClose} autoFocus>
              <ArrowLeftIcon size={16} />
            </button>
          )}
          <h2 className="text-base font-semibold text-ink">Plans</h2>
        </header>
      )}
    </RailShell>
  );
}
