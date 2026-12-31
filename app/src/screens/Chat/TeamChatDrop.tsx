import { useState, type ReactNode } from "react";
import { ChatDrop } from "../Session/Chat/ChatDrop";
import type { ComposerProps } from "../Session/Chat/Composer";

type DropProps = Pick<ComposerProps, "dropping" | "droppedFiles" | "onFilesConsumed" | "teamChatFiles">;

export function TeamChatDrop({ enabled, children }: { enabled: boolean; children(drop: DropProps): ReactNode }) {
  const [dropping, setDropping] = useState(false);
  const [files, setFiles] = useState<File[]>();
  return (
    <ChatDrop enabled={enabled} onFiles={setFiles} onDragging={setDropping} className="flex min-h-0 min-w-0 flex-1 flex-col">
      {children({
        teamChatFiles: true,
        dropping: enabled && dropping,
        droppedFiles: enabled ? files : undefined,
        onFilesConsumed: () => setFiles((current) => current === files ? undefined : current),
      })}
    </ChatDrop>
  );
}
