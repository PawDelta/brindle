/* A request to take a plan, on the plan's board card (UC-48, UC-49): yours to Accept or Reject, or your
   own to Delete, answered as on the request's page. */

import { useContext, useState, type ReactElement } from "react";
import type { DaemonClient } from "../../api/client";
import { ReasonForm } from "../../components/ReasonForm";
import { alert, main, notice, quiet } from "../../components/ui";
import type { ChatRequestDTO } from "../../store/chat";
import { verifiedChatAccount } from "../../store/chatAccount";
import { libraryChanged } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { personName, usePerson } from "../Chat/people";
import { AcceptPlanNote, refusedSays, SENT_WHEN_IT_CAN } from "../Chat/WorkRequest";
import { changedAgo } from "./libraryStages";

export type PlanRequestClient = Pick<DaemonClient, "chatAct">;

/* The requests on plan `doc` that can be answered or withdrawn here, or whose answer is still to be
   sent. What @brindle passed on is work. */
export const planRequests = (requests: ChatRequestDTO[], doc: string) => requests.filter((r) =>
  r.about?.plan === doc && (r as ChatRequestDTO & { via?: string }).via !== "brindle" &&
  (!!r.pending_decision || !!r.actions?.some((a) => a === "accept" || a === "delete")));

export function PlanRequest({ request, client, onDone }: { request: ChatRequestDTO; client: PlanRequestClient; onDone(): void }): ReactElement {
  const store = useContext(StoreContext);
  const [rejecting, setRejecting] = useState(false);
  // The answer given on this row: it stays busy until a later read replaces the row.
  const [acted, setActed] = useState<{ row: ChatRequestDTO; queued: boolean } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const busy = acted?.row === request;
  const queued = !!request.pending_decision || (busy && acted.queued);
  const mine = !!request.actions?.includes("delete");
  const other = usePerson(mine ? request.to?.sub : request.from?.sub);
  const name = personName(other)?.split(" ")[0] || (mine ? "a teammate" : request.from?.handle || "A teammate");
  const age = changedAgo(request.created_at);

  const act = (body: { action: "accept" | "reject" | "delete"; reason?: string }) => {
    const account = store && verifiedChatAccount(store.getState().chat);
    if (!account) return setError("The Team chat account changed.");
    setActed({ row: request, queued: false });
    setError(null);
    client.chatAct(request.request, body, account).then((sent) => {
      setActed({ row: request, queued: !!sent.pending });
      // The plan may have a new owner: the board and the plan read it again.
      if (body.action === "accept") libraryChanged();
      onDone();
    }, (e: unknown) => {
      setActed(null);
      setError(e instanceof Error ? e.message : String(e));
    });
  };

  return (
    <div className="flex basis-full flex-wrap items-center gap-1.5 text-xs text-ink-2" data-testid="plan-request" data-request={request.request}>
      <span className="basis-full">
        {mine ? `You asked ${name} to take this · waiting` : `${name} asked you to take this · ${/\d[mhd]$/.test(age) ? `${age} ago` : age}`} · it does not expire
      </span>
      {queued && <p className={notice} data-state="pending">{SENT_WHEN_IT_CAN}</p>}
      {request.pending_decision ? null : mine ? (
        <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} data-action="request-delete"
          onClick={() => act({ action: "delete" })}>Delete the request</button>
      ) : rejecting ? (
        <ReasonForm label="Why are you rejecting it?" placeholder={`Why? ${name} gets this with the rejection`} max={2000}
          submit="Reject" action="plan-reject-confirm" disabled={busy} busy={busy}
          onSubmit={(reason) => act({ action: "reject", reason })} onCancel={() => setRejecting(false)} />
      ) : (
        <>
          <button type="button" className={`${main} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => act({ action: "accept" })}>Accept</button>
          {request.actions?.includes("reject") && <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} onClick={() => setRejecting(true)}>Reject</button>}
          <AcceptPlanNote request={request} />
        </>
      )}
      {request.refused_action && <p className={alert} role="alert">{refusedSays(request)}</p>}
      {error && <p className={alert} role="alert">{error}</p>}
    </div>
  );
}
