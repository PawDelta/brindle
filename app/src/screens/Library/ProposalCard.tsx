/* An outside agent's Library proposal (Team chat UC-84; docs/design/team-chat/spec.md, section 1.5): a Drafting
   card on the board, and the card the server posts in the channel it landed in, marked with the agent's name.
   It changes nothing until a person approves it: Approve accepts it, and the person's own brindle then creates
   the Library item as theirs; Reject turns it down. The title and text are the agent's words, shown as data. */

import { useEffect, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { button, main } from "../../components/ui";
import type { ChatProposalDTO } from "../../store/chat";
import { useAppState } from "../../store/useStore";
import { useLibraryChat, type LibraryChat } from "./useLibraryChat";

const WHAT: Record<string, string> = { document: "Document", decision: "Decision", backlog_item: "Backlog item" };

type Phase = NonNullable<ChatProposalDTO["publication"]> | "checking" | "unavailable" | "open" | "rejected" | "closed";

export interface ProposalCardProps {
  proposal: ChatProposalDTO;
  client: Pick<DaemonClient, "chatDecide" | "chatProposals">;
  fromChat?: boolean;
}

export function ProposalCard(props: ProposalCardProps): ReactElement | null {
  const chat = useLibraryChat();
  if (!chat?.fresh(props.proposal.conv)) return null;
  return <Decision key={JSON.stringify([chat.account, props.proposal.conv, props.proposal.proposal, props.proposal.publication])} {...props} chat={chat} />;
}

function Decision({ proposal, client, chat, fromChat }: ProposalCardProps & { chat: LibraryChat }): ReactElement {
  const [phase, setPhase] = useState<Phase>(proposal.publication ?? (fromChat ? "checking" : "open"));
  const [code, setCode] = useState(proposal.code);
  const [decisionError, setDecisionError] = useState("");
  const [lookupError, setLookupError] = useState("");
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const delivery = useAppState((s) => s.chat.libraryDelivery);
  const { conv, proposal: id } = proposal;
  const approved = phase === "queued" || phase === "unavailable";
  const checking = phase === "checking";
  // Chat messages carry the original suggestion. Read its current state on mount,
  // and check the receipt after delivery, including a send that beat the decision reply.
  useEffect(() => {
    if ((!checking && !approved) || !chat.fresh(conv)) return;
    let live = true;
    client.chatProposals(conv, chat.account, id).then((got) => {
      if (!live || !chat.fresh(conv)) return;
      const card = got.proposals.find((p) => p.proposal === id && p.conv === conv);
      setCode(card?.code);
      setLookupError("");
      if (!card || card.publication) setDecisionError("");
      setPhase(card?.publication ?? (approved ? "unavailable" : card ? "open" : "closed"));
    }, (e: unknown) => {
      if (!live || !chat.fresh(conv)) return;
      setLookupError(e instanceof Error ? e.message : String(e));
      if (approved) setPhase("unavailable");
    });
    return () => { live = false; };
  }, [chat, client, conv, id, checking, approved, delivery, refresh]);
  const agent = proposal.proposed_by || "an outside agent";
  const decide = (action: "add" | "not_now") => {
    if (busy || !chat.fresh(conv)) return;
    setBusy(true);
    setDecisionError("");
    client.chatDecide(id, { action, conv }, chat.account).then((got) => {
      if (!chat.fresh(conv)) return;
      setBusy(false);
      setPhase(action === "not_now" ? "rejected" : got.publication ?? (got.library ? "queued" : "checking"));
    }, (e: unknown) => {
      if (!chat.fresh(conv)) return;
      setBusy(false);
      setDecisionError(e instanceof Error ? e.message : String(e));
      // A lost reply can follow acceptance. Check for an intent before offering Reject again.
      if (action === "add") setPhase("checking");
    });
  };
  return (
    <article className="flex flex-col gap-[7px] rounded-md border border-dashed border-line-strong bg-canvas-2 px-3 pb-2.5 pt-[11px]"
      data-testid="library-proposal" data-proposal={proposal.proposal} data-state={busy ? "busy" : phase}>
      <span className="flex items-center gap-1.5 text-[11.5px] text-ink-3">
        <b className="font-medium text-ink-2" data-field="proposed-by">Proposed by {agent}</b>
        <span className="flex-1" />
        {proposal.what && <span>{WHAT[proposal.what] ?? proposal.what}</span>}
      </span>
      <span className="text-[13.5px] font-semibold leading-[1.3] text-ink" data-remote="proposal-title">{proposal.title || "A proposal"}</span>
      <span className="text-xs text-ink-2" data-field="destination">Organization Library ({chat.account.org}) · Approval shares this with the organization under your name.</span>
      {proposal.text && <div tabIndex={0} className="max-h-64 overflow-auto whitespace-pre-wrap [overflow-wrap:anywhere] text-xs leading-[1.4] text-ink-3" data-remote="proposal-text">{proposal.text}</div>}
      {(lookupError || decisionError) && <p role="alert" className="text-xs text-fail">{lookupError || decisionError}</p>}
      {phase === "published" ? (
        <p role="status" className="text-xs text-ink">Published in the Library.</p>
      ) : approved || checking ? (
        <>
          <p role="status" className="text-xs text-ink-2">
            {phase === "unavailable" ? "Approved. Library publication status is unavailable."
              : approved ? "Approved. Library publication is queued." : "Checking proposal status…"}
          </p>
          {(approved || lookupError) && <button type="button" className={button} onClick={() => setRefresh((n) => n + 1)}>Check status</button>}
        </>
      ) : phase === "refused" || phase === "unfinished" ? (
        <>
          <p role="alert" className="text-xs text-fail">Approved. {phase === "refused" ? `The Library refused creation${code ? ` (${code})` : ""}.` : "Library creation is unfinished."}</p>
          <button type="button" className={main} disabled={busy} onClick={() => decide("add")}>Publish again</button>
        </>
      ) : phase === "closed" ? (
        <p role="status" className="text-xs text-ink-2">This proposal is no longer open.</p>
      ) : phase === "rejected" ? (
        <p role="status" className="text-xs text-ink-2">Rejected. {agent} is told.</p>
      ) : (
        <>
          <span className="text-[11.5px] text-ink-3">Nothing changes until someone approves it.</span>
          <span className="flex gap-1.5">
            <button type="button" className={`${main} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => decide("add")}>Approve</button>
            <button type="button" className={`${button} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => decide("not_now")}>Reject</button>
          </span>
        </>
      )}
    </article>
  );
}
