/* A conversation's messages, older pages on demand, the read marker at the end
   (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement, ReactNode } from "react";
import { NotBuilt } from "../../chatStub";
import type { ChatPostDTO, ChatPendingDTO } from "../../store/chat";

export interface MessageListProps {
  messages: ChatPostDTO[];
  pending: ChatPendingDTO[];
  more: boolean;
  onOlder(): void;
  renderRow(message: ChatPostDTO): ReactNode;
  readSeq: number;
  onEnd(seq: number): void;
}

export function MessageList(_props: MessageListProps): ReactElement {
  throw new NotBuilt("c1", "MessageList");
}
