/* A channel or direct conversation: header, messages, composer and the thread panel
   (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { Route } from "../../routes";

export interface ChannelViewProps {
  client: DaemonClient;
  conv: string;
  thread?: number;
  at?: number;
  navigate(route: Route): void;
}

export function ChannelView(_props: ChannelViewProps): ReactElement {
  throw new NotBuilt("c1", "ChannelView");
}
