/* A thread, in the rail beside its channel (Team chat card c1; docs/design/team-chat/spec.md, section 5.8;
   UC-13): the message it answers, its replies and a reply box. The thread is filled from the server when it
   opens; when the server could not be asked, it says the replies may be out of date. There is no Threads
   page. */

import { useTimeFormat } from "../../lib/timeFormat";
import { useEffect, type ReactElement } from "react";
import type { AnalysisDoc, DaemonClient } from "../../api/client";
import { ArrowLeftIcon, CloseIcon } from "../../components/icons";
import type { Route } from "../../routes";
import { useAppState } from "../../store/useStore";
import { chatDraftKey, chatWindow } from "../../store/chat";
import { Composer, useDraftLink, useDraftText } from "../Session/Chat/Composer";
import type { MentionScope } from "../Session/Visuals/Mentions";
import { RailShell, railIconButton } from "../Session/Visuals/ReviewRail";
import { LinkNotice, useReadMarker } from "./ChannelView";
import { LibraryLink, planMentions, type LinkableDocs } from "./LibraryLink";
import { MessageList, type Chosen } from "./MessageList";
import { isTeamSuggestion } from "./RuleSuggestion";
import { MessageRow } from "./MessageRow";
import { TeamChatDrop } from "./TeamChatDrop";
import { PendingRow, useAccountGuard, useChatSend } from "./Pending";
import { ShareLinkedPlan } from "./people";
import { useConvTitle } from "./sidebarPeople";
import { useChatWindow, useScrollTarget } from "./useChat";

export interface ThreadPanelProps {
  client: DaemonClient;
  conv: string;
  root: number;
  people?: MentionScope;
  linkable: LinkableDocs;
  /* A reply (its thread_seq) to bring into view, a search hit's. */
  at?: Chosen;
  onClose(): void;
  folded?: boolean;
  navigate(route: Route): void;
}

export function ThreadPanel({ client, conv, root, people, linkable, at, onClose, folded = false, navigate }: ThreadPanelProps): ReactElement {
  useTimeFormat();
  const hold = useChatWindow(client, conv, root);
  const scrollTarget = useScrollTarget(hold, at);
  const first = useAppState((s) => chatWindow(s.chat, conv)?.messages.find((m) => m.seq === root));
  const me = useAppState((s) => s.chat.me?.sub ?? "");
  const draftKey = useAppState((s) => chatDraftKey(s.chat, conv, root));
  const [text, setText] = useDraftText(draftKey);
  const [linked, setLinked] = useDraftLink(draftKey);
  const send = useChatSend(client, conv, root, () => linked?.id ?? null, () => people?.notified);
  const { fresh, requireAccount } = useAccountGuard(conv);
  const pickLink = (doc: AnalysisDoc) => { if (fresh()) setLinked(doc); };
  const w = hold.window;
  // The plans an "@" offers are read once one is typed.
  const mentioning = text.includes("@");
  useEffect(() => {
    if (mentioning) linkable.refresh();
    // refresh is new on each render; only the "@" asks.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [mentioning]);
  const count = first?.replies;
  const row = useAppState((s) => s.chat.convs[conv]);
  const titleOf = useConvTitle();
  // The thread's own marker (the root goes with it), kept apart from the channel's.
  const markRead = useReadMarker(client, { conv }, root);
  return (
    <RailShell label="Thread" testId="thread-panel" folded={folded} replaceWhenFolded railStyle="w-[360px] bg-canvas-2">
      <TeamChatDrop enabled={row?.state !== "archived"}>{(drop) => <>
      <div className="flex min-h-[52px] shrink-0 items-center gap-2 border-b border-line pl-4 pr-2">
        {folded && <button type="button" className="flex shrink-0 items-center gap-1.5 rounded-sm text-xs text-ink-2 hover:text-ink focus-visible:outline-2 focus-visible:outline-ink"
          aria-label="Back to conversation" onClick={onClose}><ArrowLeftIcon size={16} />
          {row && <span data-testid="thread-back">{row.type === "channel" ? "# " : ""}{titleOf(row)}</span>}</button>}
        <h2 className="text-sm font-semibold text-ink" data-testid="thread-title">Thread</h2>
        {!folded && <button type="button" className={`ml-auto shrink-0 ${railIconButton}`} aria-label="Close thread" onClick={onClose}>
          <CloseIcon size={13} />
        </button>}
      </div>
      <LinkNotice conv={conv} thread />
      {w?.unconfirmed && (
        <p role="status" data-state="stale" className="shrink-0 border-b border-line bg-surface-2 px-4 py-1.5 text-xs text-ink-2">
          These replies may be out of date: the server couldn't be asked just now.
        </p>
      )}
      {hold.failed && <p role="alert" data-state="failed" className="shrink-0 px-4 py-1.5 text-xs text-sap">Couldn't read this thread just now.</p>}
      <MessageList
        label="Replies"
        thread
        intro={first && <div>
          {!isTeamSuggestion(first) && <div className="border-b border-line pb-4"><MessageRow message={first} me={me} client={client} navigate={navigate} thread /></div>}
          {!!count && <p className="mt-4 text-xs text-ink-3">{count} {count === 1 ? "reply" : "replies"}</p>}
        </div>}
        messages={w?.messages ?? []}
        pending={w?.pending ?? []}
        more={w?.more ?? false}
        onOlder={hold.older}
        gaps={w?.gaps}
        onNewer={hold.newer}
        readSeq={0}
        onEnd={markRead}
        watermark={w?.watermark}
        restored={w?.restored}
        at={scrollTarget}
        renderRow={(m, continued) => (
          <MessageRow message={m} me={me} continued={continued} client={client} navigate={navigate} thread
            onEdit={(t) => client.chatEdit(conv, m.seq, t, root, requireAccount())}
            onDelete={() => client.chatDelete(conv, m.seq, root, requireAccount())} />
        )}
        renderPending={(p) => <PendingRow client={client} pending={p} me={me} />}
        empty={w?.loaded && !w.stale && <p className="mt-4 text-xs text-ink-3" data-state="empty">No replies yet.</p>}
      />
      <div className="shrink-0 px-4 pb-6 pt-2">
        <Composer compact="reply" value={text} onText={setText} onSend={send} {...drop} people={planMentions(people, linkable, pickLink)} placeholder={row?.state === "archived" ? "This channel is read-only" : "Reply"} draftKey={draftKey} autoFocus testId="thread-composer"
          disabled={row?.state === "archived"}
          above={linked && <ShareLinkedPlan key={linked.id} client={client} conv={conv} doc={linked.id} />}
          addSlot={(visible, onClose) => <LibraryLink {...linkable} client={client} conv={conv} visible={visible} onClose={onClose} onLink={pickLink} disabled={row?.state === "archived"} />} />
      </div>
      </>}</TeamChatDrop>
    </RailShell>
  );
}
