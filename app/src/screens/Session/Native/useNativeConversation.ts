/* A native agent's conversation, live: one events socket that follows the
   agent's transcript (?agent=<id>&agent_since=<seq>) and folds each
   agent_events message into turns.ts' Conversation. The socket reconnects on
   its own (EventStream), asking from the last seq it has, so a drop never
   replays or loses a step; the bus rows the same socket carries are the app
   stream's business and are ignored here. */

import { useContext, useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../../api/client";
import { EventStream, type WebSocketFactory } from "../../../api/events";
import { StoreContext } from "../../../store/useStore";
import type { NativeDelta, NativeEvent } from "./events";
import { EMPTY, reduce, withDeltas, type Conversation } from "./turns";

export interface NativeFollow {
  conversation: Conversation;
  /* The daemon refused to follow this agent (another identity's, or gone). */
  error: string | null;
}

export function useNativeConversation(client: Pick<DaemonClient, "eventsUrl" | "token"> | null, agentId: string | null,
                                      connect?: WebSocketFactory): NativeFollow {
  const store = useContext(StoreContext);
  const [state, setState] = useState<NativeFollow>({ conversation: EMPTY, error: null });
  const seq = useRef(0);

  useEffect(() => {
    seq.current = 0;
    setState({ conversation: EMPTY, error: null });
    if (!client || !agentId) return;
    let live = true;
    const stream = new EventStream({
      url: (since) => client.eventsUrl(since, undefined, { agent: agentId, since: seq.current }),
      token: client.token,
      // From where the app's own stream is: the bus rows before it aren't this socket's to replay.
      since: store?.getState().lastEventId ?? 0,
      connect,
      onMessage(message) {
        if (!live || message.type !== "agent_events" || message.agent_id !== agentId) return;
        if (message.error) {
          setState((s) => ({ ...s, error: message.error ?? null }));
          return;
        }
        setState((s) => {
          let c = (message.events as NativeEvent[] | undefined ?? []).reduce(reduce, s.conversation);
          c = withDeltas(c, message.deltas as NativeDelta[] | undefined ?? []);
          seq.current = c.seq;
          return c === s.conversation ? s : { conversation: c, error: null };
        });
      },
    });
    stream.start();
    return () => {
      live = false;
      stream.stop();
    };
  }, [client, agentId, store, connect]);

  return state;
}
