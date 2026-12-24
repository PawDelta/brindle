/* A Library document in a message: its title, with a link and stage for readers with access. */

import type { ReactElement } from "react";
import type { ChatLibraryLinkDTO } from "../../store/chat";
import { BOARD_STAGES } from "../Library/libraryStages";

export interface LibraryCardProps {
  link: ChatLibraryLinkDTO;
  onOpen(): void;
}

export function LibraryCard({ link, onOpen }: LibraryCardProps): ReactElement {
  const access = link.access !== false;
  const title = link.title || "Untitled";
  const stage = access && link.stage ? BOARD_STAGES.find((s) => s.id === link.stage)?.label : undefined;
  return (
    <div className="mt-1.5 text-sm leading-5 text-ink [overflow-wrap:anywhere]" data-testid="chat-library-card" data-doc={link.doc} data-access={access ? "open" : "closed"}>
      {access ? <button type="button" data-action="library-open" className="text-left font-semibold underline underline-offset-[3px]" onClick={onOpen}>{title}</button>
        : <span>{title}</span>}
      {stage && <p className="text-xs leading-[18px] text-ink-3" data-stage={link.stage}>{stage}</p>}
    </div>
  );
}
