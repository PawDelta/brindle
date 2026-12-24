/* A thread, in the rail beside its channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-13): the message it answers, its replies and a reply box. The thread is filled from the server when it
   opens; when the server could not be asked, it says the replies may be out of date. There is no Threads
   page. */

import type { ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { CloseIcon } from "../../components/icons";
import type { Route } from "../../routes";
import { useAppState } from "../../store/useStore";
import { chatDraftKey, chatWindow } from "../../store/chat";
import { Composer, useDraftText } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { RailShell } from "../Session/Visuals/ReviewRail";
import { LinkNotice, useReadMarker } from "./ChannelView";
import { MessageList, type Chosen } from "./MessageList";
import { MessageRow } from "./MessageRow";
import { useChatFeature } from "./people";
import { PendingRow, useAccountGuard, useChatSend } from "./Pending";
import { useChatWindow, useScrollTarget } from "./useChat";

export interface ThreadPanelProps {
  client: DaemonClient;
  conv: string;
  root: number;
  people?: MentionScope;
  /* A reply (its thread_seq) to bring into view, a search hit's. */
  at?: Chosen;
  onClose(): void;
  folded?: boolean;
  navigate(route: Route): void;
}

export function ThreadPanel({ client, conv, root, people, at, onClose, folded = false, navigate }: ThreadPanelProps): ReactElement {
  const hold = useChatWindow(client, conv, root);
  const brindle = useChatFeature("brindle");
  const scrollTarget = useScrollTarget(hold, at);
  const first = useAppState((s) => chatWindow(s.chat, conv)?.messages.find((m) => m.seq === root));
  const me = useAppState((s) => s.chat.me?.sub ?? "");
  const draftKey = useAppState((s) => chatDraftKey(s.chat, conv, root));
  const [text, setText] = useDraftText(draftKey);
  const send = useChatSend(client, conv, root, undefined, () => people?.notified);
  const { requireAccount } = useAccountGuard(conv);
  const w = hold.window;
  // The thread's own marker (the root goes with it), kept apart from the channel's.
  const markRead = useReadMarker(client, { conv }, root);
  return (
    <RailShell label="Thread" testId="thread-panel" folded={folded}>
      <div className="flex shrink-0 items-center gap-2 border-b border-line px-4 py-2.5">
        <h2 className="min-w-0 flex-1 truncate text-[14px] font-semibold text-ink">Thread</h2>
        <button type="button" className="inline-flex size-7 items-center justify-center rounded-md text-ink-3 hover:bg-surface-2 hover:text-ink" aria-label="Close thread" onClick={onClose}>
          <CloseIcon size={13} />
        </button>
      </div>
      <LinkNotice conv={conv} />
      {w?.unconfirmed && (
        <p role="status" data-state="stale" className="shrink-0 border-b border-line bg-surface-2 px-4 py-1.5 text-[12.5px] text-ink-2">
          These replies may be out of date: the server couldn't be asked just now.
        </p>
      )}
      {hold.failed && <p role="alert" data-state="failed" className="shrink-0 px-4 py-1.5 text-[12.5px] text-sap">Couldn't read this thread just now.</p>}
      {first && <div className="shrink-0 border-b border-line"><MessageRow message={first} me={me} client={client} navigate={navigate} compact /></div>}
      <MessageList
        label="Replies"
        messages={w?.messages ?? []}
        pending={w?.pending ?? []}
        more={w?.more ?? false}
        onOlder={hold.older}
        gaps={w?.gaps}
        onNewer={hold.newer}
        readSeq={0}
        onEnd={markRead}
        watermark={w?.watermark}
        at={scrollTarget}
        renderRow={(m) => (
          <MessageRow message={m} me={me} client={client} navigate={navigate} compact
            onEdit={(t) => client.chatEdit(conv, m.seq, t, root, requireAccount())}
            onDelete={() => client.chatDelete(conv, m.seq, root, requireAccount())} />
        )}
        renderPending={(p) => <PendingRow client={client} pending={p} me={me} />}
        empty={w && !w.stale && <p className="px-4 py-3 text-[12.5px] text-ink-3" data-state="empty">No replies yet.</p>}
      />
      <div className="shrink-0 px-3 pb-3">
        <Composer value={text} onText={setText} onSend={send} people={people} placeholder={brindle ? "Reply in thread · @ works here too" : "Reply in thread"} draftKey={draftKey} attach={false} testId="thread-composer" />
      </div>
    </RailShell>
  );
}
