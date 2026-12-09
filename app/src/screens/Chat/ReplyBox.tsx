/* A message's reply count and last reply, which opens its thread (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../../chatStub";
import type { ChatPostDTO } from "../../store/chat";

export interface ReplyBoxProps {
  count: number;
  last?: ChatPostDTO;
  onOpen(): void;
}

export function ReplyBox(_props: ReplyBoxProps): ReactElement {
  throw new NotBuilt("c1", "ReplyBox");
}
