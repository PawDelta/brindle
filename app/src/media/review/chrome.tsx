import type { ReactNode } from "react";
import { ArrowLeftIcon } from "../../components/icons";
import { title as titleClass } from "../../components/ui";
import { button, PAGE_HEAD } from "../parts";

/* What every step of the review shares: its header strip. */

export function ReviewHead({ title, onBack, backLabel = "Back to Today", children }: { title: ReactNode; onBack: () => void; backLabel?: string; children?: ReactNode }) {
  return (
    <div className={`${PAGE_HEAD} flex items-center justify-between gap-s3`}>
      <div className="flex min-w-0 items-center gap-s2">
        <button type="button" aria-label={backLabel} onClick={onBack} className={`${button} !px-2`}>
          <ArrowLeftIcon size={16} />
        </button>
        <h1 className={`${titleClass} truncate`}>{title}</h1>
      </div>
      <div className="flex shrink-0 items-center gap-s1">{children}</div>
    </div>
  );
}
