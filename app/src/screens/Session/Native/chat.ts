/* The message box (Chat/ChatBox) for a native agent. Its runner reads the
   person's messages from the agent's own queue between model calls, so there
   is no pane to paste into and no chat queue to hold: each message, its files
   saved first (POST /agents/{id}/attachments, whose note names where), goes
   to POST /agents/{id}/message and is delivered at the runner's next step. */

import type { DaemonClient } from "../../../api/client";
import type { ChatMessageDTO, ChatResultDTO } from "../../../api/schema";
import type { ChatBoxProps } from "../Chat/ChatBox";

export function nativeChat(client: Pick<DaemonClient, "attach" | "message">): ChatBoxProps["client"] {
  const send = async (id: string, m: ChatMessageDTO, typed?: boolean): Promise<ChatResultDTO> => {
    const notes: string[] = [];
    for (const file of m.attachments ?? []) notes.push((await client.attach(id, file)).text);
    const text = [m.text, ...notes].filter((t) => t.trim()).join("\n\n");
    await client.message(id, text, typed && !notes.length ? true : undefined);
    return { status: "delivered" };
  };
  return {
    chatSend: send,
    chatEnqueue: send,
    chatRemove: async (_id, messageId) => ({ removed: messageId }),
    chatSendNow: async (_id, messageId) => ({ status: "delivered", message_id: messageId }),
  };
}
