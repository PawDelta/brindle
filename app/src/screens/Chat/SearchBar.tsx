/* Search what this device has synced, in one conversation or all (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { NotBuilt } from "../../chatStub";
import type { ChatHitDTO } from "../../store/chat";

export interface SearchBarProps {
  client: DaemonClient;
  conv?: string;
  onOpen(hit: ChatHitDTO): void;
}

export function SearchBar(_props: SearchBarProps): ReactElement {
  throw new NotBuilt("c1", "SearchBar");
}
