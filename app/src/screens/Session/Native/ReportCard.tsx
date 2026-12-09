/* The report card a native conversation shows, taken out of Conversation.tsx so chat messages can
   use it (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement, ReactNode } from "react";
import { NotBuilt } from "../../../chatStub";

export interface ReportCardProps {
  title: ReactNode;
  tone?: "info" | "ask" | "done" | "warn";
  from?: ReactNode;
  children?: ReactNode;
  actions?: ReactNode;
  pinned?: boolean;
}

export function ReportCard(_props: ReportCardProps): ReactElement {
  throw new NotBuilt("c1", "ReportCard");
}
