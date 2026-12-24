import type { ReactElement } from "react";
import type { AnalysisDoc } from "../../api/client";
import { ArrowLeftIcon } from "../../components/icons";

export function PlanDetail({ plan, onBack }: { plan: Pick<AnalysisDoc, "title">; onBack(): void }): ReactElement {
  return (
    <>
      <header className="flex min-h-[52px] shrink-0 items-center border-b border-line px-5">
        <button type="button" className="inline-flex items-center gap-2 text-sm hover:underline" onClick={onBack}>
          <ArrowLeftIcon size={16} /> Plans
        </button>
      </header>
      <h2 className="px-5 pt-4 text-base font-semibold text-ink">{plan.title || "Plan"}</h2>
    </>
  );
}
