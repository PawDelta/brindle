/* A plan's parts, shared out between people: who has each one, where it stands, what a waiting one
   waits on, and what this person may do about it. The same list in the Board's task window and the plan
   detail of a channel's Plans panel. The Library decides every action (`can`); one it refuses is said in
   the part's own row, and the list always shows the Library's latest answer. */

import { useEffect, useRef } from "react";
import type { PlanOwnershipReplyDTO, PlanPartDTO, PlanPartsDTO } from "../../api/schema";
import { StateMark, stateAppearance } from "../../components/StateMark";
import { button } from "../../components/ui";
import { personName, useChatPeople } from "../Chat/people";
import { AskTeammate, partLink, type AskTeammateProps } from "./AskTeammate";
import { buildLabel, canBuildParts, nameOf, refusalText, type Action, type Ownership, type Sent } from "./PlanOwnership";
import { useWho } from "./people";

/* Where a part stands, in a word. One not started, held or not, waits or is ready, as the Library says. */
function stateWord(part: PlanPartDTO): string | null {
  switch (part.state) {
    case "working": return "Working";
    case "in review": return "In review";
    case "merged": return "Merged";
    case "cancelled": return "Cancelled";
    case "free":
    case "queued": return part.waits_on?.length ? "Waiting" : part.ready ? "Ready to start" : part.state === "queued" ? "Queued" : null;
    default: return null;
  }
}

export function PlanParts({ docId, title, parts, means, ask, conversation, focus, asking, build, buildRev, onOpen, className = "" }: {
  docId: string;
  title: string;
  parts: PlanPartsDTO;
  means?: Ownership | null;
  /* Ask a teammate, where Team chat is on; `conversation`: the one to ask in, else the person picks. */
  ask?: Omit<AskTeammateProps, "docId" | "title"> | null;
  conversation?: string;
  /* The part a notice was about: brought into view and lit. */
  focus?: string;
  /* The part whose agent waits on this person's answer. */
  asking?: string;
  /* Offer Build here: the surface shows no other. */
  build?: boolean;
  /* The revision it builds (buildRevOf). */
  buildRev?: number | null;
  onOpen(): void;
  className?: string;
}) {
  const who = useWho();
  const people = useChatPeople();
  const items = parts.items ?? [];
  const lit = useRef<HTMLLIElement>(null);
  const shown = items.some((part) => part.id === focus);
  useEffect(() => { if (shown) lit.current?.scrollIntoView?.({ block: "nearest" }); }, [focus, shown]);
  const { busy, refused } = means?.request(docId) ?? { busy: null, refused: null };
  const client = means?.client;
  const routes = means?.partsAvailable ?? false;
  const run = (action: Action, call: () => Promise<PlanOwnershipReplyDTO>, sent?: Sent) => means!.run(docId, action, call, sent);
  const person = (holder: PlanPartDTO["holder"]) => nameOf(holder, means?.viewer,
    (id) => personName(people?.rows.get(id)) || who(id));
  const titles = new Map(items.map((part) => [part.id, part.title]));
  const merged = items.filter((part) => part.state === "merged").length;
  const offerable = ask && (!conversation || ask.convs.some((conv) => conv.conv === conversation)) ? ask : null;
  const offer = (part: string) => (conv: string, to: string) => new Promise<{ client_id: string; conv: string; state: "waiting" | "sent" }>((resolve, reject) => {
    const sent = run("offer_part", () => {
      const call = client!.offerParts!(docId, [part], to, conv);
      call.then((reply) => {
        if (reply.client_id && reply.conv && reply.state) resolve({ client_id: reply.client_id, conv: reply.conv, state: reply.state });
        else reject(new Error("offer_missing_request"));
      }, reject);
      return call;
    }, { part });
    if (!sent) reject(new Error("busy"));
  });

  return <section className={className} aria-label="Parts" data-testid="plan-parts">
    <h3 className="mb-2 flex items-center justify-between gap-2 text-xs font-medium text-ink-3">
      Parts {items.length > 0 && <span className="font-normal">{merged} of {items.length} merged</span>}
    </h3>
    {!items.length && <p className="text-ink-2" data-state="no-parts">
      No parts yet. <button type="button" className="text-ink underline underline-offset-2" onClick={onOpen}>Edit the plan</button> to add them.
    </p>}
    <ul className="space-y-3">
      {items.map((part) => {
        const mine = !!part.holder && part.holder.id === means?.viewer.id;
        const waits = part.state === "free" || part.state === "queued" ? part.waits_on ?? [] : [];
        const needsAnswer = part.id === asking && part.state === "working";
        const mark = stateAppearance(needsAnswer ? "waiting" : part.state === "in review" ? "review" : part.state ?? "");
        const word = needsAnswer ? "Needs you" : stateWord(part);
        const refusal = refused?.sent.part === part.id ? refused : null;
        const take = routes && part.can?.take && client?.takeParts;
        const back = routes && part.can?.put_back && client?.putBackParts;
        const handOver = routes && part.can?.offer && client?.offerParts && offerable;
        return <li key={part.id} ref={part.id === focus ? lit : undefined} data-part={part.id} data-state={part.state}
          data-holder={part.holder?.id} data-focused={part.id === focus || undefined}
          className="-mx-1 grid grid-cols-[12px_minmax(0,1fr)_auto] items-baseline gap-x-2 rounded px-1 py-0.5 data-[focused]:bg-here">
          <StateMark mark={mark.mark} fraction={mark.fraction} className="mt-[5px] self-start" />
          <span id={`part-title-${part.id}`} className="text-ink">{part.title}</span>
          {word && <span data-field="part-state" className={`text-xs ${mark.wordClass}`}>{word}</span>}
          <div className="col-start-2 col-end-4 text-xs text-ink-3">
            <p data-field="part-holder">{!part.holder ? "Nobody has it"
              : part.state === "merged" ? `Built by ${person(part.holder)}` : mine ? "You have it" : `${person(part.holder)} has it`}</p>
            {waits.map((wait) => <p key={wait.id} data-waits-on={wait.id} data-waits-holder={wait.holder?.id}>
              Waits on {titles.get(wait.id) ?? wait.id}, which {person(wait.holder)} {wait.holder?.id === means?.viewer.id && wait.holder ? "have" : "has"}
            </p>)}
            {refusal && <p role="alert" data-state="refused" data-code={refusal.code} className="text-ink-2">{refusalText(refusal)}</p>}
            {(take || back || handOver) && <div className="mt-0.5 flex flex-wrap items-baseline gap-x-3 gap-y-1">
              {take && <button type="button" aria-describedby={`part-title-${part.id}`} data-action="take-part" className={partLink} disabled={!!busy}
                onClick={() => run("take_part", () => client.takeParts!(docId, parts.rev, [part.id]), { part: part.id })}>Take it</button>}
              {back && <button type="button" aria-describedby={`part-title-${part.id}`} data-action="put-back" className={partLink} disabled={!!busy}
                onClick={() => run("put_back", () => client.putBackParts!(docId, [part.id]), { part: part.id })}>Put it back</button>}
              {/* Only its holder's own worker can be stopped from here; someone else's part waits until it isn't running. */}
              {back && mine && refusal?.action === "put_back" && refusal.code === "task_running" && <button type="button"
                data-action="put-back-stop" className={partLink} disabled={!!busy}
                onClick={() => run("put_back", () => client.putBackParts!(docId, [part.id], true), { part: part.id })}>Stop its worker and put it back</button>}
              {handOver && <AskTeammate {...handOver} docId={docId} title={title} conversation={conversation} panel onShare={onOpen} partTitleId={`part-title-${part.id}`}
                part={{ id: part.id, running: part.state === "working" || part.state === "in review", offer: offer(part.id) }} />}
            </div>}
          </div>
        </li>;
      })}
    </ul>
    {build && routes && client?.takeParts && canBuildParts(parts) && <button type="button" data-action="build" className={`${button} mt-3`} disabled={!!busy}
      onClick={() => run("build", () => client.takeParts!(docId, buildRev ?? parts.rev))}>{buildLabel(parts, means!.viewer)}</button>}
    {build && refused?.action === "build" && <p role="alert" data-state="refused" data-code={refused.code} className="mt-2 text-xs text-ink-2">{refusalText(refused)}</p>}
  </section>;
}
