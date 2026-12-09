/* A work request: the card in a message (`compact`) or its page, with Accept, Reject and the
   exchange (Team chat card a3; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatRequestDTO } from "../../store/chat";

export interface WorkRequestProps {
  request: ChatRequestDTO;
  client: DaemonClient;
  repos: string[];
  onDone(): void;
  compact?: boolean;
}

export function WorkRequest(_props: WorkRequestProps): ReactElement {
  throw new NotBuilt("a3", "WorkRequest");
}
