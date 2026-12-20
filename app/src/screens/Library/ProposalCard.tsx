/* An outside agent's Library proposal (Team chat UC-84; docs/design/team-chat/spec.md, section 1.5): a Drafting
   card on the board, and the card the server posts in the channel it landed in, marked with the agent's name.
   It changes nothing until a person approves it: Approve accepts it, and the person's own brindle then creates
   the Library item as theirs; Reject turns it down. The title and text are the agent's words, shown as data. */

import { useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { button, main } from "../../components/ui";
import type { ChatProposalDTO } from "../../store/chat";
import { useLibraryChat, type LibraryChat } from "./useLibraryChat";

const WHAT: Record<string, string> = { document: "Document", decision: "Decision", backlog_item: "Backlog item" };

type State = { kind: "open" } | { kind: "busy" } | { kind: "approved"; title?: string | null } | { kind: "rejected" } | { kind: "failed"; error: string };

export interface ProposalCardProps {
  proposal: ChatProposalDTO;
  client: Pick<DaemonClient, "chatDecide">;
}

export function ProposalCard(props: ProposalCardProps): ReactElement | null {
  const chat = useLibraryChat();
  if (!chat) return null;
  return <Decision key={JSON.stringify([chat.account, props.proposal.conv, props.proposal.proposal])} {...props} chat={chat} />;
}

function Decision({ proposal, client, chat }: ProposalCardProps & { chat: LibraryChat }): ReactElement {
  const [state, setState] = useState<State>({ kind: "open" });
  const agent = proposal.proposed_by || "an outside agent";
  const decide = (action: "add" | "not_now") => {
    if (state.kind === "busy" || !chat.fresh()) return;
    setState({ kind: "busy" });
    client.chatDecide(proposal.proposal, { action, conv: proposal.conv }, chat.account).then(
      (got) => chat.fresh() && setState(action === "add" ? { kind: "approved", title: got.library } : { kind: "rejected" }),
      (e: unknown) => chat.fresh() && setState({ kind: "failed", error: e instanceof Error ? e.message : String(e) }),
    );
  };
  const busy = state.kind === "busy";
  return (
    <article className="flex flex-col gap-[7px] rounded-md border border-dashed border-line-strong bg-canvas-2 px-3 pb-2.5 pt-[11px]"
      data-testid="library-proposal" data-proposal={proposal.proposal} data-state={state.kind}>
      <span className="flex items-center gap-1.5 text-[11.5px] text-ink-3">
        <b className="font-medium text-ink-2" data-field="proposed-by">Proposed by {agent}</b>
        <span className="flex-1" />
        {proposal.what && <span>{WHAT[proposal.what] ?? proposal.what}</span>}
      </span>
      <span className="text-[13.5px] font-semibold leading-[1.3] text-ink" data-remote="proposal-title">{proposal.title || "A proposal"}</span>
      {proposal.text && <span className="line-clamp-3 whitespace-pre-wrap text-xs leading-[1.4] text-ink-3" data-remote="proposal-text">{proposal.text}</span>}
      {state.kind === "approved" ? (
        <p role="status" className="text-xs text-ink">{state.title ? `Approved: "${state.title}" is added to the Library as yours.` : "Approved."}</p>
      ) : state.kind === "rejected" ? (
        <p role="status" className="text-xs text-ink-2">Rejected. {agent} is told.</p>
      ) : (
        <>
          <span className="text-[11.5px] text-ink-3">Nothing changes until someone approves it.</span>
          {state.kind === "failed" && <p role="alert" className="text-xs text-sap">{state.error}</p>}
          <span className="flex gap-1.5">
            <button type="button" className={`${main} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => decide("add")}>Approve</button>
            <button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => decide("not_now")}>Reject</button>
          </span>
        </>
      )}
    </article>
  );
}
