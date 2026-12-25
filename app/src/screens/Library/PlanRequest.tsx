/* A plan offer (a request to take a plan, UC-48 and UC-49) on the plan's board card: yours to Accept or
   Decline, or your own to Withdraw, answered as on the request's card. */

import { useContext, useState, type ReactElement } from "react";
import { DaemonError, type DaemonClient } from "../../api/client";
import { alert, main, notice, quiet } from "../../components/ui";
import type { ChatRequestDTO } from "../../store/chat";
import { verifiedChatAccount } from "../../store/chatAccount";
import { libraryChanged } from "../../store/libraryReader";
import { StoreContext } from "../../store/useStore";
import { personName, usePerson } from "../Chat/people";
import { CANT_HAND_OVER, offerRefusal, offerStop, readAgain, refusedSays, SENT_WHEN_IT_CAN, stoppedSays } from "../Chat/WorkRequest";
import { changedAgo } from "./libraryStages";

export type PlanRequestClient = Pick<DaemonClient, "chatAct">;

/* The offers of plan `doc` that can be answered or withdrawn here, or whose answer is still to be sent. */
export const planRequests = (requests: ChatRequestDTO[], doc: string) => requests.filter((r) =>
  r.offer === "plan" && !r.via && r.about?.plan === doc &&
  (!!r.pending_decision || !!r.actions?.some((a) => a === "accept" || a === "delete")));

export function PlanRequest({ request, client, onDone }: { request: ChatRequestDTO; client: PlanRequestClient; onDone(): void }): ReactElement {
  const store = useContext(StoreContext);
  // The answer given on this row: it stays busy until a later read replaces the row.
  const [acted, setActed] = useState<{ row: ChatRequestDTO; queued: boolean } | null>(null);
  const [refusal, setRefusal] = useState<{ row: ChatRequestDTO; code: string; holder?: string } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const busy = acted?.row === request;
  const queued = !!request.pending_decision || (busy && acted.queued);
  const mine = !!request.actions?.includes("delete");
  const other = usePerson(mine ? request.to?.sub : request.from?.sub);
  const name = personName(other)?.split(" ")[0] || (mine ? "a teammate" : "A teammate");
  const age = changedAgo(request.created_at);
  const refused = refusal?.row === request ? refusal : null;
  const stopped = offerStop(request, refused);

  const act = (action: "accept" | "reject" | "delete") => {
    const account = store && verifiedChatAccount(store.getState().chat);
    if (!account) return setError("The Team chat account changed.");
    setActed({ row: request, queued: false });
    setError(null);
    client.chatAct(request.request, { action }, account).then((sent) => {
      setActed({ row: request, queued: !!sent.pending });
      // The plan may have a new owner: the board and the plan read it again.
      if (action === "accept") libraryChanged();
      onDone();
    }, (e: unknown) => {
      setActed(null);
      if (action !== "accept" || !(e instanceof DaemonError)) return setError(e instanceof Error ? e.message : String(e));
      const refused = offerRefusal(e);
      if (refused === "reload") onDone();
      else if ("code" in refused) setRefusal({ row: request, ...refused });
      else setError(refused.error);
    });
  };

  return (
    <div className="flex basis-full flex-wrap items-center gap-1.5 text-xs text-ink-2" data-testid="plan-request" data-request={request.request}>
      <span className="basis-full">
        {mine ? `You asked ${name} to take this · waiting` : `${name} asked you to take this · ${/\d[mhd]$/.test(age) ? `${age} ago` : age}`} · it does not expire
      </span>
      {queued && <p className={notice} data-state="pending">{SENT_WHEN_IT_CAN}</p>}
      {stopped && <p role="status" data-state="refused" data-code={stopped}>{stoppedSays(stopped, refused?.holder)}</p>}
      {(stopped && stopped !== "forbidden") || request.pending_decision ? null : mine ? (
        <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} data-action="request-delete"
          onClick={() => act("delete")}>Withdraw</button>
      ) : (
        <>
          {!stopped && <button type="button" className={`${main} px-2 py-0.5 text-xs`} disabled={busy} onClick={() => act("accept")}>Accept</button>}
          {request.actions?.includes("reject") && <button type="button" className={`${quiet} px-1.5 text-xs`} disabled={busy} onClick={() => act("reject")}>Decline</button>}
          {!stopped && <p className="basis-full text-ink-3">Accept makes the plan yours. Nothing starts until you build it.</p>}
        </>
      )}
      {request.refused_action && !stopped && !readAgain(request) && (
        <p className={alert} role="alert">{request.refused_action === "accept" ? request.refused_detail || CANT_HAND_OVER : refusedSays(request)}</p>
      )}
      {error && <p className={alert} role="alert">{error}</p>}
    </div>
  );
}
