/* A native agent's transcript events, as GET /v1/agents/{id}/events serves
   them (brindle/native/events.py, routes_read.agent_events): every line has
   `v`, `type`, `seq` (1, 2, ... across a resumed worker) and `ts` (Unix
   seconds). Streamed reply text arrives beside them as `deltas`, each after
   the event `after` names; the reply's `assistant` event then carries it all. */

interface Base {
  v: number;
  seq: number;
  ts: number;
}

export interface ToolCallRef {
  id: string;
  name: string;
  arguments: Record<string, unknown>;
}

/* A lead's message from one of its workers (its report, a pipeline note about its branch), as brindle
   records it when the message is queued (supervisor._credit): the worker's profile, its branch, and
   how long it had been working then. */
export interface WorkerRef {
  who: string;
  branch?: string | null;
  seconds?: number | null;
}

export type NativeEvent = Base &
  (
    /* `resumed`: Continue re-sending a stopped turn's message, which the stopped turn already shows. */
    | { type: "turn_start"; content: string; resumed?: boolean; sender?: string; display_content?: string; worker?: WorkerRef }
    | { type: "assistant"; content: string | null; stop_reason?: string | null; tool_calls?: ToolCallRef[]; message?: { id?: string; model?: string | null; usage?: Record<string, number> } }
    | ({ type: "tool_call" } & ToolCallRef)
    | {
        type: "permission_request";
        tool_call_id: string;
        name: string;
        arguments: Record<string, unknown>;
        /* What the app answers (brindle.native.asks): POST /v1/agents/{id}/permission {request: id}.
           Missing on transcripts written before the app could answer. */
        id?: string;
        tool?: string;
        /* The call as the request shows it: its command (Bash), else the path or glob it acts on. */
        command?: string;
        pattern?: string;
        /* "app": held for the app's answer; "inbox": the Inbox card answers it. */
        via?: "app" | "inbox";
      }
    | { type: "tool_result"; tool_call_id: string; name: string; content: string; is_error: boolean }
    | { type: "usage"; kind: "reply" | "summary"; model?: string | null; input_tokens: number; output_tokens: number; cache_read_tokens: number; total: { input_tokens: number; output_tokens: number; cache_read_tokens: number } }
    | { type: "note"; kind: "message" | "nudge" | "fold" | "max_steps" | string; text: string; sender?: string; display_content?: string; worker?: WorkerRef }
    /* About to send a model request again: `attempt` (the coming send, the first counted) of `of`,
       after `wait_seconds`, because of `reason` ("HTTP 429", "connection error"). `id`: what
       POST /agents/{id}/resend takes to send it now; null when the wait can't be cut short. */
    | { type: "backoff"; attempt: number; of: number; wait_seconds: number; reason: string; id: string | null }
    | { type: "turn_end"; reason: "done" | "max_steps" | "error" | "stopped" | string; steps: number }
    | { type: "error"; kind: string; message: string; credential?: "aws" | "google" | "key"; key_env?: string }
  );

export interface NativeDelta {
  v: number;
  type: "delta";
  after: number;
  dseq: number;
  ts: number;
  text: string;
}

/* One page of GET /v1/agents/{id}/events?since=<seq>: `next` is the seq to ask from next. */
export interface NativeEventsPage {
  v: number;
  events: NativeEvent[];
  next: number;
  more: boolean;
  deltas: NativeDelta[];
}
