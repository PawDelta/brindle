/* A Library document in a message: its title and kind, and its content only where the reader has
   access, with Ask for access otherwise (Team chat card l2; docs/design/team-chat/spec.md, section 5.8).
   Ask for access is the existing Library request (client.writeSharedDesign(doc, "access-requests",
   { role: "comment" }), as AccessRequest.tsx sends it); the Library takes no reason. */

import type { ReactElement } from "react";
import { FileIcon } from "../../components/icons";
import { button, quiet } from "../../components/ui";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES } from "../Library/libraryStages";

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
    <div data-testid="chat-library-card" data-doc={link.doc} data-access={access ? "open" : "closed"}
      className="mt-1.5 flex max-w-[520px] items-center gap-3 rounded-lg border border-line bg-surface-2 px-3 py-2">
      <FileIcon className="flex-none text-ink-3" />
      <div className="min-w-0 flex-1">
        <p className="truncate text-[13.5px] font-medium text-ink">{link.title || "Untitled"}</p>
        <p className="text-[11.5px] text-ink-3">
          <span data-field="kind">{kind}</span>
          {stage && <span data-field="stage" data-stage={link.stage}> · {stage}</span>}
          {!access && <span data-field="no-access"> · not shared with you</span>}
        </p>
      </div>
      {access
        ? <button type="button" data-action="library-open" className={`${button} px-2 py-0.5 text-xs`} onClick={onOpen}>Open</button>
        : <button type="button" data-action="library-ask" data-state={asked ? "asked" : undefined} disabled={asked}
            className={`${quiet} px-2 py-0.5 text-xs`} onClick={onAsk}>{asked ? "Asked" : "Ask for access"}</button>}
    </div>
  );
}
