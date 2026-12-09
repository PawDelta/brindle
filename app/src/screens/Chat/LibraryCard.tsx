/* A Library document in a message: its title and kind, and its content only where the reader has
   access, with Ask for access otherwise (Team chat card l2; docs/design/team-chat/spec.md, section 5.8).
   Ask for access is the existing Library request (client.writeSharedDesign(doc, "access-requests",
   { role: "comment" }), as AccessRequest.tsx sends it); the Library takes no reason. */

import type { ReactElement } from "react";
import { NotBuilt } from "../../chatStub";
import type { ChatLibraryLinkDTO } from "../../store/chat";

export interface LibraryCardProps {
  link: ChatLibraryLinkDTO;
  onOpen(): void;
  onAsk(): void;
}

export function LibraryCard(_props: LibraryCardProps): ReactElement {
  throw new NotBuilt("l2", "LibraryCard");
}
