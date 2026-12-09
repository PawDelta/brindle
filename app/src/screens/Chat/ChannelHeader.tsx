/* A conversation's header: name, members, search, and one slot each for c2's mute, s3's Active
   work and b2's Slack mark (Team chat card c1; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement, ReactNode } from "react";
import { NotBuilt } from "../../chatStub";
import type { ChatConvDTO } from "../../store/chat";

export interface ChannelHeaderProps {
  conv: ChatConvDTO;
  onMembers(): void;
  onSearch(q: string): void;
  slots?: ReactNode;
}

export function ChannelHeader(_props: ChannelHeaderProps): ReactElement {
  throw new NotBuilt("c1", "ChannelHeader");
}
