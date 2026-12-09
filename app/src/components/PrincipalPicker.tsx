/* The picker for people, teams and supervisor sessions (Team chat card c1;
   docs/design/team-chat/spec.md, section 5.8). */

import type { ReactElement } from "react";
import { NotBuilt } from "../chatStub";
import type { ChatPrincipalDTO, Who } from "../store/chat";

export interface PrincipalPickerProps {
  value: Who[];
  onChange(value: Who[]): void;
  load(q: string): Promise<ChatPrincipalDTO[]>;
  kinds: ("person" | "team" | "session")[];
  label: string;
}

export function PrincipalPicker(_props: PrincipalPickerProps): ReactElement {
  throw new NotBuilt("c1", "PrincipalPicker");
}
