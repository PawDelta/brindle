/* The design doc's parts that aren't text (PlanReader.tsx): a decision's alternatives as a table
   to pick from, with who voted for each, and the split's tasks as cards, which after approval
   are the live board. */

import type { Plan } from "../../../api/client";
import type { PlanAlongsideDTO, PlanDecisionDTO, PlanWorkerDTO } from "../../../api/schema";
import { BrindleAvatar } from "../../../components/BrindleAvatar";
import { alert, chip, pill, quiet } from "../../../components/ui";
import { createContext, useContext, useState, useSyncExternalStore } from "react";
import { StoreContext } from "../../../store/useStore";
import { message } from "./chrome";
import { peerClass } from "./docAwareness";
import { DeliveryStatus, useQueuedPick } from "./PlanDelivery";

const card = "flex min-w-0 flex-col gap-2 rounded-lg border bg-canvas p-3 text-[12.5px] text-ink-2";
const cardTitle = "text-[13.5px] font-semibold leading-5 text-ink";
/* Cards share a row evenly, and a few of them don't stretch across a wide window. */
const CARD_MAX = 410;
const fileChip = "rounded-sm border border-line bg-surface-2 px-1 font-mono text-[10.5px] leading-[18px] text-ink-2";
/* A chip in a tone: the reader's header, once approved. */
export const passChip = `${chip} whitespace-nowrap border border-pass/40 bg-pass-soft text-pass`;

/* Who wrote or voted: the engine's "person" is the one reading, "supervisor" the session's. */
export const personName = (who: string) => (who === "person" ? "You" : who === "supervisor" ? "brindle"
  : who.startsWith("teammate:") ? "A teammate" : who);

/* "A · Your own server" is confirmed as "Confirm A"; a label with no such lead, by its name. */
export const shortName = (optionLabel: string) => /^([A-Za-z0-9]{1,3})\s*[·:.)-]\s/.exec(optionLabel)?.[1] ?? optionLabel;

/* Who picked what on a decision, the person first: "You: A · David: B". A teammate's pick on the
   author's own plan comes as "teammate:<account>"; `name` gives an account its name where known. */
export function picksLine(d: PlanDecisionDTO, name: (who: string) => string = personName): string {
  /* An own answer (brindle/plan_answers.py) by its words: "You: Other: ‘only on holidays’". */
  const own = (option: string) => d.answers?.find((a) => a.id === option);
  const label = (option: string) => (own(option) ? `Other: ‘${own(option)!.text}’` : shortName(d.options.find((o) => o.id === option)?.label ?? option));
  const picks = Object.entries(d.votes ?? {}).flatMap(([option, voters]) => voters.map((who) => ({ who, option })))
    .filter((p) => d.options.some((o) => o.id === p.option) || !!own(p.option))
    .sort((a, b) => Number(b.who === "person") - Number(a.who === "person"));
  return picks.map((p) => `${name(p.who.replace(/^teammate:/, ""))}: ${label(p.option)}`).join(" · ");
}

export const displayName = (person?: { first_name?: string | null; last_name?: string | null; display_name?: string | null; name?: string | null; email?: string | null }) =>
  (person?.first_name?.trim() && person?.last_name?.trim() ? `${person.first_name.trim()} ${person.last_name.trim()}` : "")
  || person?.display_name?.trim() || person?.name?.trim() || person?.email?.trim() || "";

/* First and last name, or the email's first letter. Unknown account IDs get no initials. */
export const initials = (who: string) => {
  const name = who.trim();
  if (!name || (/\d/.test(name) && !name.includes("@"))) return "?";
  if (name.includes("@")) return /^\p{L}/u.test(name) ? name[0].toUpperCase() : "?";
  const words = name.split(/\s+/).filter(Boolean);
  return (words.length > 1 ? `${words[0][0]}${words.at(-1)![0]}` : words[0][0]).toUpperCase();
};

const noSubscribe = () => () => {};
/* The signed-in account; a reader rendered without the app's store (a test, a preview) has none. */
/* This person's own name where the app has no signed-in account to read it from (the website's reader). */
export const OwnName = createContext("");

export function useAccount() {
  const store = useContext(StoreContext);
  return useSyncExternalStore(store?.subscribe ?? noSubscribe, () => store?.getState().account ?? null);
}

/* Everyone has a colour of their own, the same as their caret's in a live doc (docAwareness.ts). */
export function Avatar({ who, small, ring }: { who: string; small?: boolean; ring?: "wait" | "done" | "dim" }) {
  const account = useAccount();
  const own = useContext(OwnName);
  if (who === "supervisor") return <span role="img" aria-label="brindle" title="brindle" className="inline-flex flex-none"><BrindleAvatar small={small} /></span>;
  const colour = who === "person" ? "var(--branch)" : `var(--group-${Number(peerClass(who).slice("loro-peer-".length)) + 2})`;
  const rings = ring === "wait" ? "shadow-[0_0_0_1.5px_var(--canvas),0_0_0_3px_var(--sap)]" : ring === "done" ? "shadow-[0_0_0_1.5px_var(--canvas),0_0_0_3px_var(--pass)]" : ring === "dim" ? "opacity-[var(--dim)]" : "";
  /* A name's initials ("Maya Chen" → MC). An email with no name behind it gives its first letter only. */
  const name = account?.signed_in ? displayName(account) : own;
  const letters = who === "person" ? (name ? initials(name) : "Y") : initials(who);
  return (
    <span title={personName(who)} style={{ backgroundColor: colour }} className={`inline-grid flex-none place-items-center rounded-full font-mono font-semibold leading-none text-canvas ${small ? "size-4 text-[7.5px]" : "size-5 text-[9px]"} ${rings}`}>
      {letters}
    </span>
  );
}

/* Whether two workers can run concurrently: neither is ordered after the other, directly or through a chain. */
function unorderedCheck(plan: Plan): (a: string, b: string) => boolean {
  const direct = new Map(plan.split.map((w) => [w.id, w.after ?? []]));
  const before = new Map<string, Set<string>>();
  for (const w of plan.split) {
    const seen = new Set<string>();
    const stack = [...(direct.get(w.id) ?? [])];
    while (stack.length) {
      const id = stack.pop()!;
      if (id === w.id || seen.has(id)) continue;
      seen.add(id);
      for (const prev of direct.get(id) ?? []) stack.push(prev);
    }
    before.set(w.id, seen);
  }
  return (a, b) => a !== b && !before.get(a)?.has(b) && !before.get(b)?.has(a);
}

/* Files more than one unordered worker of the split expects to change, with those workers. */
export function overlaps(plan: Plan): Map<string, string[]> {
  const by = new Map<string, string[]>();
  for (const w of plan.split) for (const f of new Set(w.files ?? [])) by.set(f, [...(by.get(f) ?? []), w.id]);
  const unordered = unorderedCheck(plan);
  const out = new Map<string, string[]>();
  for (const [f, ws] of by) {
    const clash = ws.filter((a) => ws.some((b) => unordered(a, b)));
    if (clash.length > 1) out.set(f, clash);
  }
  return out;
}

const optionRow = "grid grid-cols-[14px_minmax(0,1.15fr)_minmax(0,1.5fr)_minmax(0,.8fr)_60px] items-start gap-3 border-b px-2.5";

/* A decision's alternatives as a table: one row each, the picked one marked, the supervisor's pick
   "recommended", the trade-offs as + and − lines, the files it would touch, and who voted for it.
   A row is a radio: the person's selection is sent with their verdict. */
export function Decision({ decision: d, chosen, open, onPick, nameOf }: { decision: PlanDecisionDTO; chosen: string | null; open: boolean; onPick(option: string): void; nameOf?(who: string): string }) {
  const delivery = useQueuedPick(d.id);
  if (delivery && delivery.state !== "unconfirmed") chosen = delivery.state === "refused" ? null : delivery.body.option ?? chosen;
  return (
    <div role="radiogroup" aria-label={d.title} className="-mx-2.5 grid min-w-0 [overflow-wrap:anywhere] font-sans text-[13px] leading-normal">
      {delivery && <DeliveryStatus item={delivery} />}
      <div aria-hidden className={`${optionRow} border-line-strong pb-1.5 pt-1 text-[11px] font-medium uppercase tracking-[0.08em] text-ink-3`}>
        <span />
        <span>Option</span>
        <span>For and against</span>
        <span>Touches</span>
        <span>Votes</span>
      </div>
      {d.options.map((o) => {
        const picked = chosen === o.id;
        const votes = d.votes?.[o.id] ?? [];
        return (
          <div key={o.id} role="radio" aria-checked={picked} aria-label={o.label} aria-disabled={!open} tabIndex={open ? 0 : -1}
            className={`${optionRow} py-2.5 text-ink-2 ${picked ? "rounded-md border-transparent bg-branch-soft" : "border-line"} ${open ? "cursor-pointer" : ""}`}
            onClick={() => open && onPick(o.id)}
            onKeyDown={(e) => {
              if (!open || (e.key !== " " && e.key !== "Enter")) return;
              e.preventDefault();
              onPick(o.id);
            }}>
            <span aria-hidden className={`mt-1 size-3 rounded-full ${picked ? "border-4 border-branch" : "border-[1.5px] border-line-strong"} ${delivery?.state === "refused" && delivery.body.option === o.id ? "border-dashed" : ""}`} />
            <span className="grid min-w-0 justify-items-start gap-0.5">
              <b className="font-medium text-ink">{o.label}</b>
              {o.id === d.mine && <span className={`${pill} max-w-full whitespace-normal text-pass`}>recommended</span>}
              {o.detail && <span>{o.detail}</span>}
            </span>
            <span className="grid gap-px">
              {o.pros?.map((t, i) => (
                <span key={`p${i}`} data-tradeoff="pro" className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-1.5">
                  <span className="font-mono text-pass">+</span>
                  {t}
                </span>
              ))}
              {o.cons?.map((t, i) => (
                <span key={`c${i}`} data-tradeoff="con" className="grid grid-cols-[auto_minmax(0,1fr)] gap-x-1.5">
                  <span className="font-mono text-sap">−</span>
                  {t}
                </span>
              ))}
            </span>
            <span className="flex flex-wrap gap-1">
              {o.touches?.map((f) => <code key={f} className="rounded-sm bg-surface-2 px-1 font-mono text-[11.5px] text-ink-2">{f}</code>)}
            </span>
            <span className="flex min-h-5 flex-wrap items-center gap-1 text-ink-3" data-votes={votes.length}>
              {votes.length ? votes.map((v) => <Avatar key={v} who={v === "person" ? "person" : nameOf?.(v) ?? "A teammate"} small />) : "none"}
            </span>
          </div>
        );
      })}
    </div>
  );
}

/* The proving test as a status chip: grey until it runs, red failing, green passing. */
const proof: Record<NonNullable<PlanWorkerDTO["test_state"]>, { tone: string; mark: string }> = {
  "not run": { tone: "bg-surface-2 text-ink-3", mark: "○" },
  failing: { tone: "bg-fail-soft text-fail", mark: "✗" },
  passing: { tone: "bg-pass-soft text-pass", mark: "✓" },
};
const stateTone: Partial<Record<NonNullable<PlanWorkerDTO["state"]>, string>> = { merged: "text-pass", cancelled: "text-fail" };

/* Work the supervisor assigned outside the open plan, with the reason it gave: it runs now
   instead of waiting on the plan. Stop cancels a queued task or removes a started one's
   workspace (its branch is kept); it never kills a worker. */
export function Alongside({ rows, onStop }: { rows: PlanAlongsideDTO[]; onStop?(task: string): Promise<unknown> }) {
  const [stopping, setStopping] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  if (!rows.length) return null;
  const stop = async (task: string) => {
    setStopping(task);
    setError(null);
    try {
      await onStop!(task);
    } catch (e) {
      setError(`Couldn't stop it: ${message(e)}`);
    } finally {
      setStopping(null);
    }
  };
  return (
    <section aria-label="Running alongside this plan" className="grid min-w-0 grid-cols-1 gap-1.5" data-testid="plan-alongside">
      <h3 className="text-xs font-semibold text-ink-2">Running alongside this plan</h3>
      <ul className="grid grid-cols-1 gap-1">
        {rows.map((r) => (
          <li key={r.task_id} className="flex items-baseline gap-3 text-[12.5px]" data-testid={`alongside-${r.task_id}`} data-state={r.state}>
            <span className="min-w-0 flex-1">
              <span className="block truncate text-ink" title={r.title}>{r.title}</span>
              <span className="block [overflow-wrap:anywhere] text-ink-3">{r.reason}</span>
            </span>
            <span className={`shrink-0 font-mono text-[11px] ${stateTone[r.state] ?? "text-ink-2"}`}>{r.state}</span>
            {onStop && r.can_stop && (
              <button type="button" className={`${quiet} -my-0.5 shrink-0 text-xs`} disabled={stopping !== null} aria-label={`Stop ${r.title}`} onClick={() => void stop(r.task_id)}>
                Stop
              </button>
            )}
          </li>
        ))}
      </ul>
      {error && <p role="alert" className={alert}>{error}</p>}
    </section>
  );
}

/* The split as task cards: each worker, the files it changes (a file another worker changes too
   is flagged) and the one test that proves it. Approved, the cards are live: where each worker
   is, and its test's last result. */
export function Tasks({ plan, shared }: { plan: Plan; shared: Map<string, string[]> }) {
  const live = plan.state === "approved";
  const unordered = unorderedCheck(plan);
  return (
    <>
      {shared.size > 0 && (
        <p role="alert" className={alert} data-testid="split-overlaps">
          {[...shared].map(([f, ws]) => `${f} is in ${ws.join(" and ")}`).join("; ")}. Workers that change the same file can conflict: order them with after, or redirect.
        </p>
      )}
      <ol aria-label="Proposed split" className="grid grid-cols-[repeat(auto-fit,minmax(230px,1fr))] gap-2.5" style={{ maxWidth: plan.split.length * CARD_MAX }}>
        {plan.split.map((w) => {
          const tested = w.test_state ?? "not run";
          const state = w.state ?? "queued";
          return (
            <li key={w.id} className={`${card} ${tested === "passing" ? "border-pass/45" : "border-line-strong"}`} data-testid={`task-${w.id}`}>
              <h4 className={cardTitle}>{w.title}</h4>
              <p className="font-mono text-[11px] text-ink-3">
                {`worker ${w.id}`}
                {w.after?.length ? ` · after ${w.after.join(", ")}` : ""}
                {live && " · "}
                {live && <span className={stateTone[state] ?? "text-ink-2"}>{state}</span>}
              </p>
              {live && (w.task_id || w.agent_id) && (
                <p className="-mt-1 font-mono text-[10.5px] text-ink-3">
                  {[w.task_id && `task ${w.task_id}`, w.agent_id && `worker ${w.agent_id}`].filter(Boolean).join(" · ")}
                </p>
              )}
              {!!w.files?.length && (
                <span className="flex flex-wrap gap-1">
                  {w.files.map((f) => {
                    const others = shared.get(f)?.filter((id) => unordered(w.id, id));
                    return others?.length ? (
                      <code key={f} className="rounded-sm border border-sap/60 bg-sap-soft px-1 font-mono text-[10.5px] leading-[18px] text-sap" title={`also in ${others.join(", ")}`} data-overlap="true">
                        {`${f} ⚠ also ${others.join(", ")}`}
                      </code>
                    ) : (
                      <code key={f} className={fileChip}>{f}</code>
                    );
                  })}
                </span>
              )}
              <p data-test-state={tested} className={`mt-auto flex items-start gap-1.5 rounded-md px-[7px] py-1 font-mono text-[11px] ${proof[tested].tone}`}>
                {w.test && <span aria-hidden>{proof[tested].mark}</span>}
                <span className="min-w-0 break-words">
                  {w.test ? `proves it: ${w.test}` : "no test named"}
                  {live && ` · ${tested}`}
                </span>
              </p>
            </li>
          );
        })}
      </ol>
    </>
  );
}
