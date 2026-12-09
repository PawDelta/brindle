/* One message. It dispatches on the message's kind; a kind it does not know renders as plain text
   with its sender. Later cards add one case each (Team chat card c1; docs/design/team-chat/spec.md,
   sections 3.1 and 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";
import type { ChatPostDTO, ChatNotice } from "../../store/chat";

export interface MessageRowProps {
  message: ChatPostDTO;
  me: string;
  compact?: boolean;
  onReply?(): void;
  onEdit?(text: string): void;
  onDelete?(): void;
  onNotice?(notice: ChatNotice): void;
  client: DaemonClient;
  navigate(route: Route): void;
}

export function MessageRow(_props: MessageRowProps): ReactElement {
  throw new NotBuilt("c1", "MessageRow");
}
