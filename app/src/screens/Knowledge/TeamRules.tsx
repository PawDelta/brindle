/* The Library's Team rules view: the organization's rules and each repository's, with their scope
   (Team chat card r2; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";

export interface TeamRulesProps {
  client: DaemonClient;
  repos: string[];
  canEdit: boolean;
}

export function TeamRules(_props: TeamRulesProps): ReactElement {
  throw new NotBuilt("r2", "TeamRules");
}
