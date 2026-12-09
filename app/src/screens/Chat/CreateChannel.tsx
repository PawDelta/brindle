/* Create a channel, optionally suggested from a repository (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatConvDTO } from "../../store/chat";

export interface CreateChannelProps {
  client: DaemonClient;
  onCreated(conv: ChatConvDTO): void;
  onClose(): void;
  canPrivate: boolean;
  suggested?: { name: string; repo: string };
}

export function CreateChannel(_props: CreateChannelProps): ReactElement {
  throw new NotBuilt("c1", "CreateChannel");
}
