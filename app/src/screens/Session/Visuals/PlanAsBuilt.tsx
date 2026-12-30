/* Check a plan's latest version against the code and update the plan to match it
   (brindle/plan_as_built.py holds the contract). PlanReader mounts it under the version's status.

   What is on screen follows `plan.comparison`, for the person whose plan it is (never a teammate, an
   earlier version read-only, or an open draft):
   - none or closed, on an approved, building or shipped version: Check the plan against the code,
     and when that helps
   - comparing: that the session is comparing, or re-checking the ones to fix
   - review: each difference with what the plan says, what the code does and where, Fix or Accept and
     a note. Choices are kept here until sent, by one button: Send fixes if any is Fix, else Update
     the plan, which sends the choices and starts the update in that press. With nothing open,
     accepted or to fix, the code matches the plan: no update, only Check again
   - updating: that the session is writing it. The plan is updated when it has, with no approval
   - proposed (the session changed something that wasn't accepted): what changed
     (`planAsBuiltChanges`, read for the `as_built_rev` on screen; an answer for another is dropped)
     and the commit it was checked against (`commit_sha`). Approve as the current plan, and a note
     to write it again, are in the reader's bottom bar (`actionsHost`), or here while it has no place
     for them. They hold their place, disabled, while the changes are read, and go if that fails
   While it is the session's turn, Ask again shows only if `session_stopped`: it starts a new one.
   There is no sign-off step: an as-built version's approvers are only told. PlanReader offers no
   Build on a version with `as_built`, even one in the approved phase, shows it as As built, and
   shows its commit, who approved it and when, and the session that wrote it.
   Every press sends `comparison.turn`. When the turn on screen changes, choices for differences that
   are still open and read the same are kept, the others dropped.

   Without a `client` (someone who can't act on the plan) the state shows, with no actions. */

import { useEffect, useId, useLayoutEffect, useState } from "react";
import { createPortal } from "react-dom";
import type { DocRevisionComparison, Plan, PlanDifference, PlanVersionAction } from "../../../api/client";
import { LoadingButton } from "../../../components/LoadingButton";
import { button, field, main } from "../../../components/ui";
import type { PlanAsBuiltClient } from "./client";
import { message } from "./chrome";
import { DocHistoryComparison } from "./DocHistory";
import { usePlanDraft } from "./planDrafts";

export type AsBuiltStep = "compare" | "choose" | "update" | "approve-as-built";

export interface PlanAsBuiltProps {
  plan: Plan;
  client?: PlanAsBuiltClient;
  /* A press is on its way: nothing else can be pressed. */
  busy: boolean;
  /* Where the bottom bar takes the actions on an updated plan. */
  actionsHost?: HTMLElement | null;
  /* The reader's own way to take a step (PlanReader's runStep): it drops a reply for a plan or
     revision no longer on screen, and shows a refusal. Answers whether it went through. */
  run(step: AsBuiltStep, call: () => Promise<PlanVersionAction>): Promise<boolean>;
}

type Choice = "fix" | "accept";
/* What the person set on a difference and hasn't sent, with how the difference read then. */
type Unsent = { reads: string; choice?: Choice; note?: string };
const reads = (version: number, d: PlanDifference) =>
  JSON.stringify([version, d.state, d.kind, d.section ?? null, d.plan_says, d.code_does, d.refs ?? []]);

const CHOICES: Record<Choice, string> = { fix: "Fix the code", accept: "Accept as built" };
const KINDS: Record<PlanDifference["kind"], string> = { missing: "Missing from the code", different: "The code differs", extra: "Only in the code" };
const STATES: Record<PlanDifference["state"], string> = { open: "Not decided yet", to_fix: "To fix", accepted: "Accepted", fixed: "Fixed" };
const differencesOf = (n: number) => `${n} ${n === 1 ? "difference" : "differences"}`;

export function PlanAsBuilt({ plan, client, busy, actionsHost, run }: PlanAsBuiltProps) {
  const version = plan.version?.version;
  const compared = plan.comparison && plan.comparison.version === version ? plan.comparison : null;
  const differences = compared?.differences ?? [];
  const ids = useId();
  const [unsent, setUnsent] = usePlanDraft<Record<string, Unsent>>("as-built");
  const [rewrite, setRewrite] = usePlanDraft<{ rev: number; text: string }>("as-built-note");
  const mine = (d: PlanDifference) => {
    const set = unsent?.[d.id];
    return compared && set?.reads === reads(compared.version, d) ? set : undefined;
  };
  // A choice on a difference that now reads differently is dropped for good: the old words coming
  // back later don't bring it with them.
  useLayoutEffect(() => {
    if (!compared || !unsent) return;
    const now = new Map((compared.differences ?? []).map((d) => [d.id, reads(compared.version, d)]));
    const kept = Object.entries(unsent).filter(([id, set]) => now.get(id) === set.reads);
    if (kept.length !== Object.keys(unsent).length) setUnsent(kept.length ? Object.fromEntries(kept) : null);
  });

  // The as-built text's changes, read for the text on screen: an answer for another is dropped.
  const rev = compared?.state === "proposed" ? compared.as_built_rev ?? null : null;
  const wanted = client && rev != null ? `${plan.id}/${version}/${rev}` : null;
  const [answer, setAnswer] = useState<{ wanted: string; changes?: DocRevisionComparison; failed?: string } | null>(null);
  const [tries, setTries] = useState(0);
  useEffect(() => {
    if (!wanted) return;
    let active = true;
    setAnswer(null);
    void client!.planAsBuiltChanges(plan.id, version!).then(
      (changes) => {
        if (active) setAnswer(changes.revision.rev === rev ? { wanted, changes } : { wanted, failed: "The updated plan changed while it was read." });
      },
      (e) => { if (active) setAnswer({ wanted, failed: `Couldn't read the changes: ${message(e)}` }); },
    );
    return () => { active = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- `wanted` names the plan, version and text
  }, [wanted, client, tries]);
  const read = answer && answer.wanted === wanted ? answer : null;

  // An open draft (phase draft or paused) has no comparison to show.
  const phase = plan.phase;
  if (version == null || (phase !== "approved" && phase !== "building" && phase !== "shipped")) return null;
  if (!compared && !client) return null;

  const turn = compared?.turn ?? 0;
  const state = compared?.state ?? "closed";
  const press = (step: AsBuiltStep, call: (client: PlanAsBuiltClient) => Promise<PlanVersionAction>) => run(step, () => call(client!));

  const choiceOf = (d: PlanDifference): Choice | undefined => mine(d)?.choice ?? (d.state === "accepted" ? "accept" : undefined);
  const noteOf = (d: PlanDifference) => mine(d)?.note ?? d.note ?? "";
  const set = (d: PlanDifference, change: Partial<Unsent>) =>
    setUnsent({ ...unsent, [d.id]: { ...mine(d), ...change, reads: reads(compared!.version, d) } });
  // What one press sends: every open difference, and an accepted one the person changed.
  const sending = differences.filter((d) => d.state === "open"
    || (d.state === "accepted" && (choiceOf(d) !== "accept" || noteOf(d).trim() !== (d.note ?? ""))));
  const fixing = sending.some((d) => choiceOf(d) === "fix");
  // Nothing open, accepted or to fix: the plan already reads as the code, and an update is refused.
  const matches = !differences.some((d) => d.state !== "fixed");
  const toUpdate = differences.some((d) => d.state === "accepted") && !differences.some((d) => d.state === "open" || d.state === "to_fix");
  const send = () => press("choose", (c) => c.choosePlanDifferences(plan.id, version, turn, sending.map((d) => {
    const note = noteOf(d).trim();
    return { id: d.id, choice: choiceOf(d)!, ...(note || d.note ? { note } : {}) };
  })));

  const toFix = differences.filter((d) => d.state === "to_fix");
  const listed = state === "review" ? differences : state === "comparing" ? toFix : [];
  const difference = (d: PlanDifference, i: number) => {
    const heading = `${ids}-${i}`;
    const where = plan.sections.find((s) => s.id === d.section)?.title ?? "Not in a section";
    return (
      <li key={d.id} className="grid gap-1 border-t border-line pt-2" data-testid="plan-difference" data-id={d.id} data-state={d.state}>
        <p id={heading} className="m-0 font-medium text-ink">{`${where} · ${KINDS[d.kind]}`}</p>
        {d.plan_says && <p className="m-0 whitespace-pre-wrap"><span className="text-ink-3">Plan says · </span>{d.plan_says}</p>}
        {d.code_does && <p className="m-0 whitespace-pre-wrap"><span className="text-ink-3">Code does · </span>{d.code_does}</p>}
        {!!d.refs?.length && <p className="m-0 font-mono text-[11.5px] text-ink-3">{d.refs.join(", ")}</p>}
        {client && state === "review" && (d.state === "open" || d.state === "accepted") ? (
          <>
            {d.state === "open" && d.choice && <p className="m-0 text-ink-3">{`You chose ${CHOICES[d.choice]} before. It still differs.`}</p>}
            <div className="flex flex-wrap items-center gap-2">
              <div role="group" aria-labelledby={heading} className="inline-flex overflow-hidden rounded-md border border-line-strong text-xs">
                {(["fix", "accept"] as const).map((choice) => (
                  <button key={choice} type="button" aria-pressed={choiceOf(d) === choice} disabled={busy} data-testid={`plan-difference-${choice}`}
                    onClick={() => set(d, { choice })}
                    className={`cursor-pointer px-2.5 py-0.5 focus-visible:-outline-offset-2 disabled:cursor-not-allowed disabled:opacity-45 ${choiceOf(d) === choice ? "bg-here font-medium text-ink" : "text-ink-3 enabled:hover:text-ink"}`}>
                    {CHOICES[choice]}
                  </button>
                ))}
              </div>
              <input type="text" className={`${field} min-w-0 flex-1`} aria-label={`Note on ${where}: ${d.code_does || d.plan_says}`} placeholder="Note"
                data-testid="plan-difference-note" value={noteOf(d)} onChange={(e) => set(d, { note: e.target.value })} />
            </div>
          </>
        ) : (
          <p className="m-0 text-ink-3">{[STATES[d.state], d.note].filter(Boolean).join(" · ")}</p>
        )}
      </li>
    );
  };

  const stopped = !!compared?.session_stopped && (state === "comparing" || state === "updating");
  const words = stopped ? "The session stopped before it finished."
    : state === "comparing" ? (toFix.length ? `The session is fixing and checking ${differencesOf(toFix.length)}.` : "The session is comparing the plan with the code.")
    : state === "review" ? (matches ? "The code matches the plan." : `${differencesOf(differences.length)} between the plan and the code.`)
    : state === "updating" ? "The session is updating the plan to match the code."
    : state === "proposed" ? "The session changed something you didn't accept. Read the changes before you approve."
    : null;

  const note = rewrite && rewrite.rev === rev ? rewrite.text : "";
  const check = (label: string) => (
    <LoadingButton wrapClassName="justify-self-start" className={`${button} text-xs`} disabled={busy} data-testid="plan-compare" data-again="compare"
      onClick={() => press("compare", (c) => c.comparePlan(plan.id, version, turn))}>
      {label}
    </LoadingButton>
  );

  // Nothing is approved or sent back before its changes are on screen.
  const unread = !read?.changes;
  // A failed read takes the actions' place, so its Try again is wherever they are.
  const actions = wanted && (read?.failed ? (
    <div role="alert" className="flex min-w-0 flex-wrap items-center justify-end gap-2 text-fail">
      <p className="m-0">{read.failed}</p>
      <button type="button" className={`${button} text-xs`} data-testid="plan-as-built-reread" onClick={() => setTries((n) => n + 1)}>Try again</button>
    </div>
  ) : (
    <div className="flex min-w-0 flex-wrap items-center justify-end gap-2">
      <input type="text" className={`${field} w-[220px] min-w-0`} aria-label="What to write differently" placeholder="What to write differently" disabled={unread}
        data-testid="plan-as-built-note" value={note} onChange={(e) => setRewrite({ rev: rev!, text: e.target.value })} />
      <LoadingButton className={`${button} text-xs`} disabled={busy || unread || !note.trim()} data-testid="plan-as-built-rewrite" data-again="update"
        onClick={() => press("update", (c) => c.updatePlanAsBuilt(plan.id, version, turn, note.trim()))}>
        Write it again
      </LoadingButton>
      <LoadingButton className={`${main} text-xs`} disabled={busy || unread} data-testid="plan-as-built-approve" data-again="approve-as-built"
        onClick={() => press("approve-as-built", (c) => c.approvePlanAsBuilt(plan.id, version, turn))}>
        Approve as the current plan
      </LoadingButton>
    </div>
  ));

  return (
    <section aria-label="Check the plan against the code" className="grid min-w-0 gap-2 font-sans text-[12.5px] leading-normal text-ink-2 [overflow-wrap:anywhere]"
      data-testid="plan-as-built" data-state={compared?.state ?? "none"}>
      {words && <p role="status" className="m-0">{words}</p>}
      {listed.length > 0 && <ul className="m-0 grid list-none gap-2 p-0" aria-label="Differences">{listed.map(difference)}</ul>}
      {client && state === "closed" && (
        <div className="grid gap-1">
          {check("Check the plan against the code")}
          <p className="m-0 text-ink-3">Use this when the code has moved on from the plan.</p>
        </div>
      )}
      {client && state === "review" && matches && check("Check again")}
      {client && state === "review" && (sending.length > 0 || toUpdate) && (
        <div className="grid gap-1">
          <LoadingButton wrapClassName="justify-self-start" className={`${main} text-xs`} disabled={busy || sending.some((d) => !choiceOf(d))}
            data-testid="plan-differences-send" data-state={fixing ? "fix" : "update"} data-again={sending.length ? "choose" : "update"}
            onClick={sending.length ? send : () => press("update", (c) => c.updatePlanAsBuilt(plan.id, version, turn))}>
            {fixing ? "Send fixes" : "Update the plan"}
          </LoadingButton>
          {!fixing && <p className="m-0 text-ink-3">The plan is updated once the session has written it, without another approval.</p>}
        </div>
      )}
      {client && stopped && (
        <LoadingButton wrapClassName="justify-self-start" className={`${button} text-xs`} disabled={busy} data-testid="plan-as-built-again"
          data-again={state === "comparing" ? "compare" : "update"}
          onClick={() => state === "comparing" ? press("compare", (c) => c.comparePlan(plan.id, version, turn))
            : press("update", (c) => c.updatePlanAsBuilt(plan.id, version, turn))}>
          Ask again
        </LoadingButton>
      )}
      {state === "proposed" && compared?.commit_sha && <p className="m-0">Checked against commit <code>{compared.commit_sha.slice(0, 7)}</code>.</p>}
      {wanted && !read && <p role="status" className="m-0 text-ink-3">Reading the changes…</p>}
      {read?.changes && (
        <div data-testid="plan-as-built-changes" data-rev={rev}>
          <DocHistoryComparison key={read.changes.revision.rev} comparison={read.changes} preview />
        </div>
      )}
      {actions && (actionsHost ? createPortal(actions, actionsHost) : actions)}
    </section>
  );
}
