/* The offer of a channel for a repository the person works in (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../../chatStub";

export interface SuggestedChannelProps {
  repo: string;
  name: string;
  onCreate(): void;
  onDismiss(): void;
}

export function SuggestedChannel(_props: SuggestedChannelProps): ReactElement {
  throw new NotBuilt("c1", "SuggestedChannel");
}
