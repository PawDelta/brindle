/* A thread beside its channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";

export interface ThreadPanelProps {
  client: DaemonClient;
  conv: string;
  root: number;
  onClose(): void;
  folded?: boolean;
}

export function ThreadPanel(_props: ThreadPanelProps): ReactElement {
  throw new NotBuilt("c1", "ThreadPanel");
}
