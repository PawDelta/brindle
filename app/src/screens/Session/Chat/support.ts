/** Whether this engine takes the message box's messages: its /v1/meta says
 * `chat` once its chat routes send and queue for real. Keep the last answer
 * for the same client while a new session checks again.
 */
import { useEffect, useState } from "react";
import type { DaemonClient } from "../../../api/client";

type Client = Pick<DaemonClient, "meta">;

const known = new WeakMap<Client, { chat: boolean; read: number }>();
let reads = 0;

export function useChatSupport(client: Client): boolean {
  const [supported, setSupported] = useState(() => ({ client, chat: known.get(client)?.chat ?? false }));
  // A different client starts with its own answer, if it has one.
  const shown = supported.client === client ? supported : { client, chat: known.get(client)?.chat ?? false };
  if (shown !== supported) setSupported(shown);
  useEffect(() => {
    let current = true;
    const read = ++reads;
    client.meta().then(
      (meta) => {
        if (!current) return;
        const previous = known.get(client);
        const answer = previous && previous.read > read ? previous : { chat: meta.chat === true, read };
        known.set(client, answer);
        setSupported((state) => state.client === client && state.chat === answer.chat ? state : { client, chat: answer.chat });
      },
      () => {},
    );
    return () => {
      current = false;
    };
  }, [client]);
  return shown.chat;
}
