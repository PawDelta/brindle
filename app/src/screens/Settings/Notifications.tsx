/* Settings, Notifications: what notifies, the pause, and how supervisors' messages to the person
   notify (Team chat card c2; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";

export interface NotificationsProps {
  client: DaemonClient;
}

export function Notifications(_props: NotificationsProps): ReactElement {
  throw new NotBuilt("c2", "Notifications");
}
