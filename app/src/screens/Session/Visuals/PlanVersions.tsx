/* A plan's drafts and versions in the reader (docs/design/plan-versions.md): the header that says
   Draft or Version N and its state, the picker of every version (newest first, the open draft
   first; every version but the latest is Archived and opens read-only), and the "Building paused"
   banner with its two ways out. The words are the ones the Inbox and the Library use too. */

import { dateTimeTitle, useTimeFormat } from "../../../lib/timeFormat";
import { useState, type ReactNode } from "react";
import type { Plan, PlanVersion, PlanVersionSummary } from "../../../api/client";
import type { PlanGateDTO } from "../../../api/schema";
import { Menu } from "./PlanDesignDoc";
import { quiet } from "../../../components/ui";

export type VersionState = PlanVersionSummary["state"];

/* "Draft", or "Version N". */
export const versionName = (v: { version?: number | null; draft?: boolean } | null | undefined): string =>
  !v || v.draft || v.version == null ? "Draft" : `Version ${v.version}`;

/* A version's state as the reader, the Inbox and the Library say it; null for a draft, which has none. */
export function stateWords(state: VersionState, gate?: PlanGateDTO | null): string | null {
  switch (state) {
    case "draft":
      return null;
    case "asking":
      return gate?.state === "changes_requested" ? "Changes requested" : "Needs your approval";
    case "approved":
      return "Ready to build";
    case "building":
      return "Building";
    case "shipped":
      return "Shipped";
    case "paused":
      return "Building paused";
    case "archived":
      return "Archived";
  }
}

/* A version updated to what the code does says so, with the commit it was checked against, in
   place of "Ready to build" or "Building": nothing is left to build. */
export function asBuiltWords(words: string | null, v?: PlanVersionSummary | null): string | null {
  if (!v?.as_built) return words;
  const built = v.as_built_commit ? `As built at ${v.as_built_commit.slice(0, 7)}` : "As built";
  return !words || v.state === "approved" || v.state === "building" ? built : `${words} · ${built}`;
}

/* An as-built version's record: the commit, who approved it and when, the session that wrote it. */
export function AsBuiltRecord({ version: v, nameOf }: { version?: PlanVersionSummary | null; nameOf(who: string): string }) {
  useTimeFormat();
  if (!v?.as_built) return null;
  const who = v.approved_by === "person" ? "you" : v.approved_by ? nameOf(v.approved_by) : null;
  return (
    <p className="m-0 font-sans text-[12.5px] text-ink-2 [overflow-wrap:anywhere]" data-testid="plan-as-built-record" data-version={v.version ?? undefined}>
      As built.
      {v.as_built_commit && <> Checked against commit <code title={v.as_built_commit}>{v.as_built_commit.slice(0, 7)}</code>.</>}
      {who && ` Approved by ${who}${v.approved_at ? ` on ${dateTimeTitle(new Date(v.approved_at * 1000))}` : ""}.`}
      {v.as_built_by && ` Written by session ${v.as_built_by}.`}
    </p>
  );
}

/* As the code has it and never built, also once marked shipped by hand: its state is approved, but no
   build started or is to come. */
export const neverBuilt = (plan: Plan): boolean => !!plan.version?.as_built
  && (plan.phase === "approved" || (plan.phase === "shipped" && plan.version.built_at === null));

/* A version out for approval, approved, building or shipped: its text is frozen, and the engine refuses
   an edit, an accepted suggestion or a restore on it (`frozen`). Changing it starts a new draft. */
export const isFrozen = (plan: Plan): boolean => plan.phase === "asking" || plan.phase === "approved" || plan.phase === "building" || plan.phase === "shipped";

/* A draft opened after a version (choosing Editing on it starts one): Discard draft sits beside
   Editing, so a draft started by mistake is undone without asking again. */
export interface DraftControl {
  run(): void;
  busy: boolean;
  disabled: boolean;
}

export function DraftButton({ draft, className }: { draft: DraftControl; className: string }) {
  return (
    <button type="button" className={className} data-testid="plan-discard-draft" data-again="discard"
      data-state={draft.busy ? "pressed" : draft.disabled ? "blocked" : "ready"} disabled={draft.disabled || draft.busy} onClick={draft.run}>
      Discard draft
    </button>
  );
}

/* What the reader is showing: the current revision (the open draft, else the latest version), or an
   earlier version read-only. */
export interface ShownVersion {
  version: number | null;
  state: VersionState;
  readOnly: boolean;
}

/* Action guards name the latest local version, even while reading a new draft over it. */
export function latestVersionNumber(plan: Plan): number | null {
  return plan.versions?.find((v) => !v.draft && v.version != null)?.version ?? plan.version?.version ?? null;
}

export function currentVersion(plan: Plan): ShownVersion {
  const draft = plan.phase === "draft" || plan.phase === "paused";
  const top = plan.versions?.[0] ?? (!draft && plan.version?.rev === plan.rev ? plan.version : null);
  if (!top || top.draft || top.version == null) return { version: null, state: "draft", readOnly: false };
  return { version: top.version, state: top.state, readOnly: false };
}

/* An earlier version as the reader shows it: its own frozen text, nothing to write on. */
export function versionPlan(plan: Plan, v: PlanVersion): Plan {
  return {
    ...plan, rev: v.rev, title: v.title ?? plan.title, lede: v.lede, sections: v.sections, markdown: v.markdown,
    decisions: v.decisions, ask: v.ask ?? plan.ask, threads: [], outbox: [], verdict: null, gate: null, can_edit: false,
  };
}

/* The toolbar's version: its header, and, when there is more than one to read, the picker. */
export function VersionPicker({ plan, shown, onPick }: {
  plan: Plan;
  shown: ShownVersion;
  onPick(version: number | null): void;
}) {
  const [open, setOpen] = useState(false);
  const words = asBuiltWords(stateWords(shown.state, shown.readOnly ? null : plan.gate),
    plan.versions?.find((v) => !v.draft && v.version === shown.version));
  const header = (
    <span className="whitespace-nowrap" data-testid="plan-version" data-version={shown.version ?? undefined} data-state={shown.state}
      data-readonly={shown.readOnly || undefined}>
      {versionName({ version: shown.version })}{words && ` · ${words}`}
    </span>
  );
  const versions = plan.versions ?? [];
  if (versions.length < 2 && !shown.readOnly) return <span className="px-[9px] text-xs text-ink-2">{header}</span>;
  const current = versions[0];
  const isShown = (v: PlanVersionSummary) => (shown.readOnly ? v.version === shown.version && !v.draft : v === current);
  return (
    <Menu label={header} buttonClass={`${quiet} px-[9px] text-xs !text-ink-2`} title="Every version of this plan" place="down" open={open} onOpenChange={setOpen}
      testid="plan-version-menu" panelClass="w-[280px] max-w-[86vw]">
      <ul className="m-0 grid list-none gap-0.5 p-0" aria-label="Versions">
        {versions.map((v) => {
          const state = asBuiltWords(stateWords(v.state, v === current ? plan.gate : null), v);
          return (
            <li key={v.draft ? "draft" : v.version}>
              <button type="button" className={`${quiet} w-full justify-between text-left text-xs`} data-testid="plan-version-option"
                data-version={v.version ?? undefined} data-state={v.state} aria-current={isShown(v) || undefined}
                onClick={() => { setOpen(false); onPick(v === current ? null : v.version ?? null); }}>
                <span>{versionName(v)}</span>
                {state && <span className="text-ink-3">{state}</span>}
              </button>
            </li>
          );
        })}
      </ul>
    </Menu>
  );
}

/* "Building paused" (PlanDTO.paused): a new draft holds Version N, whose queued work waits. Its two
   ways out: build the next version (ask for approval, approve it, then Build), or discard the draft,
   which resumes Version N at once with no new approval. `ask` and `discard` are the reader's own
   controls for those steps (absent where this reader can't take them). */
export function PausedBanner({ paused, ask, discard, oneStep = false, unsent = false }: { paused: NonNullable<Plan["paused"]>; ask: ReactNode; discard: ReactNode; oneStep?: boolean;
  /* What the person wrote hasn't gone back yet, which disables Approve and build. */
  unsent?: boolean }) {
  const n = paused.version;
  const canDiscard = paused.ways_out.includes("discard_draft");
  const drafting = paused.draft_rev != null;
  return (
    <div role="status" className="grid gap-1.5 rounded-md border border-line bg-here-block px-3 py-2 font-sans text-[12.5px] text-ink-2"
      data-testid="plan-paused" data-version={n} data-ways={paused.ways_out.join(" ")}>
      <p className="m-0"><b className="font-semibold text-ink">Building paused.</b> A new draft is holding Version {n}; its queued work waits.</p>
      <p className="m-0">
        {oneStep ? (unsent ? "Send back what you wrote before building the next version." : "To build the next version, Approve and build.") :drafting ? "To build the next version, ask for approval, approve it, then Build." : "The next version is out for approval: approve it, then Build."}
        {canDiscard && ` Or discard the draft and Version ${n} resumes at once.`}
      </p>
      {(drafting || canDiscard) && <div className="flex flex-wrap items-center gap-2">{drafting && ask}{canDiscard && discard}</div>}
    </div>
  );
}
