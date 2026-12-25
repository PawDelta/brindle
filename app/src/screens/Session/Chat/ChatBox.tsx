/** The session's message box, as approved (chat-ui5, queue option A): the shared Composer under the live
 * CLI, with what only a session has around it.
 * Send owner: client.chatSend, or chatEnqueue while the agent is busy (the Composer keeps the draft and its lock).
 * Queue owner: snapshot queue chips inside the box, remove/send-now actions.
 * Status owner: the line that says the agent is working or waits on the person, and Stop beside Send.
 * Pane owner: hosts this box below the live CLI and forwards session drops.
 */
import { useEffect, useRef, useState, type Ref } from "react";
import { sendActivePingOnUse } from "../../../api/activePing";
import { DaemonError, type DaemonClient } from "../../../api/client";
import type { ChatMessageDTO, QueuedChatMessageDTO } from "../../../api/schema";
import { ClockIcon, CloseIcon } from "../../../components/icons";
import { StateMark } from "../../../components/StateMark";
import { button } from "../../../components/ui";
import { Composer, lineCount, plural, removeClass, said, useDraftText, type ChatBoxTyping, type ComposerSend } from "./Composer";

export { clearChatDrafts, lineCount, PASTE_BYTES, PASTE_LINES, type ChatBoxTyping } from "./Composer";

export interface ChatBoxProps {
  client: Pick<DaemonClient, "chatRemove" | "chatSendNow"> & {
    chatSend(id: string, message: ChatMessageDTO, typed?: boolean): ReturnType<DaemonClient["chatSend"]>;
    chatEnqueue(id: string, message: ChatMessageDTO, typed?: boolean): ReturnType<DaemonClient["chatEnqueue"]>;
  };
  activityClient?: DaemonClient;
  agentId: string;
  busy: boolean;
  queue: QueuedChatMessageDTO[];
  /** Pane forwards dropped files here, including screenshots without paths.
   * Consume each batch once, then call onFilesConsumed. */
  droppedFiles?: File[];
  onFilesConsumed?(): void;
  /** Refresh snapshot after a successful mutation. */
  onChanged?(): void | Promise<void>;
  /** Who the message goes to, as the empty box says it ("Message brindle"). */
  recipient?: string;
  /** The empty box's whole line, in place of "Message <recipient>". */
  placeholder?: string;
  /** The CLI's short name, for the line that says a busy one queues. */
  provider?: string;
  /** Files are being dragged over the session: the empty box says where they land. */
  dropping?: boolean;
  /** What's typed or pasted in the agent's pane while the box stands in for its hidden prompt comes here. */
  typing?: Ref<ChatBoxTyping>;
  /** The agent's name ("developer"), for the status line: it names the agent, as the header does. */
  agent?: string;
  /** Its turn waits on the person's answer to a permission card above the box. */
  asking?: boolean;
  /** The person's Stop for the running turn: shown beside Send while `busy`. */
  onStop?(): Promise<unknown>;
  /** In the drawn session view: prose-size text, the softer edge and its one shadow. */
  native?: boolean;
}

export function ChatBox({ client, activityClient, agentId, busy, queue, droppedFiles, onFilesConsumed, onChanged, recipient = "Claude Code", provider = "Claude", dropping = false, typing, agent, asking = false, onStop, native = false, placeholder }: ChatBoxProps) {
  const [text, setText] = useDraftText(agentId);
  const [stopping, setStopping] = useState(false);
  const [error, setError] = useState<string | null>(null);
  // Queued here and not in the snapshot yet; removed or sent here and still in it.
  const [held, setHeld] = useState<QueuedChatMessageDTO[]>([]);
  const [gone, setGone] = useState<ReadonlySet<string>>(new Set());
  const [acting, setActing] = useState<ReadonlySet<string>>(new Set());
  // Messages Send now left queued because the agent waits on a permission
  // request only the person answers: their chip says so, not the error line.
  const [unanswered, setUnanswered] = useState<ReadonlySet<string>>(new Set());

  const shown = useRef({ agentId, mounted: true });
  shown.current.agentId = agentId;
  useEffect(() => {
    const now = shown.current;
    now.mounted = true;
    return () => { now.mounted = false; };
  }, []);
  const still = (id: string) => shown.current.mounted && shown.current.agentId === id;

  // Another agent's box: nothing of the last one's queue or error carries over.
  const [owner, setOwner] = useState(agentId);
  if (owner !== agentId) {
    setOwner(agentId);
    setError(null);
    setHeld([]);
    setGone(new Set());
    setActing(new Set());
  }

  const refresh = async () => {
    try {
      await onChanged?.();
    } catch {
      // The next snapshot brings it.
    }
  };

  // A busy agent's message waits in brindle's queue; the engine may still queue one sent to an idle agent.
  // The Composer clears what was sent once this resolves; the snapshot refresh then runs behind it.
  const send = async (send: ComposerSend) => {
    const { text: body, files } = send;
    const started = agentId;
    const message: ChatMessageDTO = files.length ? { text: body, attachments: files } : { text: body };
    // Only the native view's keyboard input attests a model choice (the engine decides).
    const typed = native && send.typed === true;
    const result = await (busy ? client.chatEnqueue(started, message, typed) : client.chatSend(started, message, typed));
    if (activityClient) void sendActivePingOnUse(activityClient);
    if (!still(started)) return;
    const id = result.status === "queued" ? result.message_id : null;
    if (id) setHeld((now) => [...now, { id, text: body, attachments: files.map((f) => f.name) }]);
    void refresh().then(() => {
      if (id && still(started)) setHeld((now) => now.filter((m) => m.id !== id));
    });
  };

  // -- queue owner ------------------------------------------------------------
  // The snapshot is authoritative. Option A: one line per chip inside the box,
  // above the draft, with Send now and remove on each.
  const waiting = [...queue, ...held.filter((h) => !queue.some((q) => q.id === h.id))].filter((m) => !gone.has(m.id));
  const actOn = async (id: string, action: "remove" | "now") => {
    if (acting.has(id)) return;
    setUnanswered((now) => {
      if (!now.has(id)) return now;
      const next = new Set(now);
      next.delete(id);
      return next;
    });
    const target = agentId;
    const mark = (set: (update: (now: ReadonlySet<string>) => ReadonlySet<string>) => void, on: boolean) =>
      set((now) => {
        const next = new Set(now);
        if (on) next.add(id);
        else next.delete(id);
        return next;
      });
    mark(setActing, true);
    // A removed message leaves at once; one sent now stays, dimmed, until the engine has it.
    if (action === "remove") mark(setGone, true);
    setError(null);
    try {
      await (action === "remove" ? client.chatRemove(target, id) : client.chatSendNow(target, id));
      if (!still(target)) return;
      mark(setGone, true);
      await refresh();
    } catch (e) {
      if (!still(target)) return;
      if (action === "now" && e instanceof DaemonError && e.code === "permission_pending") setUnanswered((now) => new Set(now).add(id));
      else setError(`${action === "remove" ? "Not removed" : "Not sent"}: ${said(e)}`);
    } finally {
      if (still(target)) {
        mark(setGone, false);
        mark(setActing, false);
      }
    }
  };

  return (
    <Composer
      value={text}
      onText={setText}
      onSend={send}
      busy={busy}
      placeholder={placeholder ?? `Message ${recipient}`}
      draftKey={agentId}
      dropping={dropping}
      droppedFiles={droppedFiles}
      onFilesConsumed={onFilesConsumed}
      typing={typing}
      native={native}
      testId="chat-box"
      error={error}
      onError={setError}
      above={waiting.length > 0 && (
        <ul className="flex flex-col gap-1.5" aria-label="Queued messages">
          {waiting.map((m) => (
            <QueueChip key={m.id} message={m} busy={acting.has(m.id)} unanswered={unanswered.has(m.id) ? provider : null} onSendNow={() => void actOn(m.id, "now")} onRemove={() => void actOn(m.id, "remove")} />
          ))}
        </ul>
      )}
      notice={asking ? (
        <p className="flex items-center gap-2 truncate text-ink-3" data-testid="chat-waiting">
          <StateMark mark="waiting" label="Waiting" />
          <span><span className="text-ink">Waiting on your answer above.</span> Send adds your message to the queue.</span>
        </p>
      ) : busy ? (
        <p className="flex items-center gap-2 truncate text-ink-3" data-testid="chat-busy">
          <StateMark mark="working" label="Working" />
          <span>{agent ?? provider} is <span className="text-work">working</span>. Send adds your message to the queue.</span>
        </p>
      ) : null}
      actions={busy && onStop && (
        <button
          type="button"
          className={button}
          data-testid="chat-stop"
          disabled={stopping}
          onClick={() => {
            // One Stop at a time: a second click while the first is on its way is not sent again.
            if (stopping) return;
            setStopping(true);
            setError(null);
            onStop().catch((e: unknown) => setError(said(e))).finally(() => setStopping(false));
          }}
        >
          Stop
        </button>
      )}
    />
  );
}

/* One queued message, on one line however long it is: the start of its first line, how many more
   lines there are, Send now and remove. `unanswered`: the CLI's name, when Send now was refused
   because it waits on a permission request the person must answer first. */
function QueueChip({ message, busy, unanswered, onSendNow, onRemove }: { message: QueuedChatMessageDTO; busy: boolean; unanswered: string | null; onSendNow(): void; onRemove(): void }) {
  const lines = lineCount(message.text);
  const first = message.text.split("\n").find((line) => line.trim()) ?? "";
  const attached = message.attachments ?? [];
  return (
    <li data-testid="queue-chip" data-lines={lines} className={`flex h-[30px] items-center gap-2.5 rounded-md border border-line bg-surface-2 pl-2.5 pr-1.5 ${busy ? "opacity-[var(--dim)]" : ""}`}>
      <ClockIcon size={14} className="shrink-0 text-ink-3" />
      <span data-testid="queue-preview" title={message.text} className="min-w-0 flex-1 text-[13.5px] text-ink" style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
        {first || attached.join(", ")}
      </span>
      {lines > 1 && <span className="shrink-0 font-mono text-xs text-ink-3">+{plural(lines - 1, "line")}</span>}
      {attached.length > 0 && !!first && <span className="shrink-0 font-mono text-xs text-ink-3">{plural(attached.length, "file")}</span>}
      {unanswered && (
        <span role="status" data-testid="queue-note" data-state="permission-pending" className="min-w-0 shrink truncate text-xs text-ink">
          Answer {unanswered}'s permission request first
        </span>
      )}
      <button type="button" className={`${button} shrink-0 px-2 text-xs`} disabled={busy} onClick={onSendNow}>
        Send now
      </button>
      <button type="button" className={removeClass} disabled={busy} aria-label="Remove queued message" onClick={onRemove}>
        <CloseIcon size={12} />
      </button>
    </li>
  );
}
