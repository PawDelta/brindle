/* The message box shared by a session's chat and a channel: ChatBox keeps its own props and
   renders this (Team chat card c1; l2 fills `addSlot`; docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement, ReactNode } from "react";
import type { Attachment } from "../../../api/attachments";
import { NotBuilt } from "../../../chatStub";
import type { ChatMention } from "../../../store/chat";
import type { MentionScope } from "../Visuals/Mentions";

export interface ComposerSend {
  text: string;
  files: Attachment[];
  mentions: ChatMention[];
  here: boolean;
}

export interface ComposerProps {
  value: string;
  onText(text: string): void;
  onSend(send: ComposerSend): void;
  busy?: boolean;
  placeholder: string;
  people?: MentionScope;
  draftKey: string;
  addSlot?: ReactNode;
  dropping?: boolean;
  droppedFiles?: File[];
  onFilesConsumed?(): void;
}

export function Composer(_props: ComposerProps): ReactElement {
  throw new NotBuilt("c1", "Composer");
}
