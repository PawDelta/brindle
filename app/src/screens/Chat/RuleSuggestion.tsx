/* A suggested team rule in a message, with its scope and Add or Dismiss (Team chat card r2;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatPostDTO } from "../../store/chat";

export interface RuleSuggestionProps {
  message: ChatPostDTO;
  conv: string;
  client: DaemonClient;
}

export function RuleSuggestion(_props: RuleSuggestionProps): ReactElement {
  throw new NotBuilt("r2", "RuleSuggestion");
}
