/** The session as a drop target: files dragged anywhere over the live CLI or the
 * message box light the message box's edge, the session itself staying as it is,
 * and a drop hands the files to the message box, where they wait as chips for
 * Send. These are the webview's own (HTML5) drags, so a screenshot's floating
 * thumbnail, which has no path, lands like any file.
 */
import { useRef, type DragEvent, type ReactNode } from "react";
import { carriesFiles } from "../../../api/attachments";

export interface ChatDropProps {
  /** Off, the session takes no drags here and they go on to whatever else listens (the terminal's own). */
  enabled: boolean;
  onFiles(files: File[]): void;
  /** Told while files are over the session, for the message box's drop line and its "Drop to attach…". */
  onDragging?(over: boolean): void;
  className?: string;
  children: ReactNode;
}

export function ChatDrop({ enabled, onFiles, onDragging, className = "", children }: ChatDropProps) {
  // Enters and leaves come per element crossed: the drag has left once they even out.
  const depth = useRef(0);
  // Taken here, and kept from the window's listeners: the terminal under it would attach the file itself.
  const taken = (e: DragEvent) => {
    if (!enabled || !carriesFiles(e.dataTransfer)) return false;
    e.preventDefault();
    e.stopPropagation();
    return true;
  };
  return (
    <div
      className={`relative ${className}`}
      data-testid="chat-drop"
      onDragEnter={(e) => {
        if (!taken(e)) return;
        depth.current += 1;
        onDragging?.(true);
      }}
      onDragOver={(e) => {
        if (!taken(e)) return;
        e.dataTransfer.dropEffect = "copy";
      }}
      onDragLeave={(e) => {
        if (!taken(e)) return;
        depth.current = Math.max(0, depth.current - 1);
        if (depth.current === 0) onDragging?.(false);
      }}
      // Cleared as a drop starts, whichever child takes it: the CLI pane stops a drop from bubbling up to here.
      onDropCapture={() => {
        depth.current = 0;
        onDragging?.(false);
      }}
      onDrop={(e) => {
        if (!taken(e)) return;
        const files = Array.from(e.dataTransfer.files);
        if (files.length) onFiles(files);
      }}
    >
      {children}
    </div>
  );
}
