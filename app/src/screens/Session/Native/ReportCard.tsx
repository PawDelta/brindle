/* The report card a native conversation shows, taken out of Conversation.tsx so chat messages can use it:
   worker reports now, and later "Told by", work requests and brindle's own cards (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement, ReactNode } from "react";
import { StateMark } from "../../../components/StateMark";

export interface ReportCardProps {
  title: ReactNode;
  tone?: "info" | "ask" | "done" | "warn";
  from?: ReactNode;
  children?: ReactNode;
  actions?: ReactNode;
  pinned?: boolean;
  testId?: string;
}

/* The soft fill the drawn view's cards sit on. */
export const soft = "bg-[color-mix(in_srgb,var(--surface-2)_55%,transparent)]";

/* A card: its title line (and who it is from, beside it), what it says, and its buttons. */
export function ReportCard({ title, tone = "info", from, children, actions, pinned = false, testId }: ReportCardProps): ReactElement {
  return (
    <div className={`rounded-card ${tone === "ask" ? "bg-here-block" : soft} px-3 py-2 text-[13px] leading-[20px]`} data-testid={testId} data-tone={tone} data-pinned={pinned || undefined}>
      <div className="mb-1 flex flex-wrap items-baseline gap-x-1.5">
        {tone === "ask" && <StateMark mark="waiting" label="Waiting" />}
        {tone === "warn" && <StateMark mark="stopped" label="Stopped" />}
        <span className="font-medium text-ink">{title}</span>
        {from}
      </div>
      {children}
      {actions && <div className="mt-2 flex flex-wrap items-center gap-2">{actions}</div>}
    </div>
  );
}
