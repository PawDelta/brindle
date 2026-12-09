/* The channel's Active work: each member's supervisor sessions, with Tell, Check status and the log
   (Team chat card s3; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";
import type { ChatWorkRow } from "../../store/chat";

export interface ActiveWorkProps {
  client: DaemonClient;
  conv: string;
  onTell(session: ChatWorkRow): void;
  onStatus(session: ChatWorkRow): void;
  onOpenLog(session: ChatWorkRow): void;
  navigate(route: Route): void;
}

export function ActiveWork(_props: ActiveWorkProps): ReactElement {
  throw new NotBuilt("s3", "ActiveWork");
}
