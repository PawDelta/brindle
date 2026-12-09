/* A conversation's members: list, add, remove (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatConvDTO } from "../../store/chat";

export interface MembersProps {
  client: DaemonClient;
  conv: ChatConvDTO;
  onClose(): void;
}

export function Members(_props: MembersProps): ReactElement {
  throw new NotBuilt("c1", "Members");
}
