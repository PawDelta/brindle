/* A supervisor's tag, owner and goal, shown on its messages (Team chat card s3;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../../chatStub";

export interface SupervisorChipProps {
  tag: string;
  owner: string;
  goal?: string;
  state?: string;
  onOpen?(): void;
}

export function SupervisorChip(_props: SupervisorChipProps): ReactElement {
  throw new NotBuilt("s3", "SupervisorChip");
}
