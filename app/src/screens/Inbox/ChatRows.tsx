/* The Inbox rows for chat: mentions, direct messages, followed threads and requests to join
   (Team chat card c2; docs/design/team-chat/spec.md, sections 5.8 and 5.9). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";
import type { Row } from "./queue";

export interface ChatRowsProps {
  row: Row;
  client: DaemonClient;
  navigate(route: Route): void;
  onRead(keys: string[]): void;
}

export function ChatRows(_props: ChatRowsProps): ReactElement {
  throw new NotBuilt("c2", "ChatRows");
}
