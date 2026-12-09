/* Settings, Organization, Outside agents: register, scope, rotate and revoke (Team chat card a3;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatConvDTO } from "../../store/chat";

export interface OutsideAgentsProps {
  client: DaemonClient;
  channels: ChatConvDTO[];
  canControl: boolean;
}

export function OutsideAgents(_props: OutsideAgentsProps): ReactElement {
  throw new NotBuilt("a3", "OutsideAgents");
}
