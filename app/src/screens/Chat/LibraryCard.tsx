/* A Library document in a message: its title and kind, and its content only where the reader has
   access, with Ask for access otherwise (Team chat card l2; docs/design/team-chat/spec.md, section 5.8).
   Ask for access is the existing Library request (client.writeSharedDesign(doc, "access-requests",
   { role: "comment" }), as AccessRequest.tsx sends it); the Library takes no reason. */

import type { ReactElement } from "react";
import { button } from "../../components/ui";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES } from "../Library/libraryStages";
import { AttachmentCard } from "./AttachmentCard";

export interface LibraryCardProps {
  link: ChatLibraryLinkDTO;
  onOpen(): void;
  onAsk(): void;
  /* Ask for access was sent (or is on its way): the button says so and stays off. */
  asked?: boolean;
}

const KINDS: Record<string, string> = { plan: "Plan", design: "Design", decision: "Decision", document: "Document",
  backlog_item: "Backlog item", analysis: "Analysis" };

export function LibraryCard({ link, onOpen, onAsk, asked = false }: LibraryCardProps): ReactElement {
  const access = link.access !== false;
  const kind = link.kind ? (KINDS[link.kind] ?? link.kind) : "Library";
  const stage = access && link.stage ? BOARD_STAGES.find((s) => s.id === link.stage)?.label : undefined;
  return (
    <div data-testid="chat-library-card" data-doc={link.doc} data-access={access ? "open" : "closed"}>
      <AttachmentCard kind={<span data-field="kind">{kind}</span>} title={link.title || "Untitled"}
        facts={!access
          ? <span data-field="no-access">You do not have access to this {link.kind === "plan" ? "plan" : "Library item"}, so only its title is shown.</span>
          : stage && <span data-field="stage" data-stage={link.stage}>{stage}</span>}
        action={access
          ? <button type="button" data-action="library-open" className={`${button} px-[9px] text-xs`} onClick={onOpen}>Open in Library</button>
          : <button type="button" data-action="library-ask" data-state={asked ? "asked" : undefined} disabled={asked}
              className={`${button} px-[9px] text-xs`} onClick={onAsk}>{asked ? "Asked" : "Ask for access"}</button>} />
    </div>
  );
}
