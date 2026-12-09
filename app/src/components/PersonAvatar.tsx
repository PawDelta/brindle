/* One avatar for a person, a supervisor, an outside agent, a Slack user or brindle itself, in place
   of the five initials copies (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../chatStub";

export interface PersonAvatarProps {
  name: string;
  sub?: string;
  size?: "sm" | "md";
  kind?: "person" | "supervisor" | "agent" | "slack" | "brindle";
}

export function PersonAvatar(_props: PersonAvatarProps): ReactElement {
  throw new NotBuilt("c1", "PersonAvatar");
}
