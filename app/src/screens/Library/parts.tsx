/* The pieces a list row and a board card share: the stage pill, the linked work item, the
   reviewers' faces with their sign-off rings, and how the scope a design lives in is named. */

import { useState } from "react";
import type { AnalysisDoc, DaemonClient, DesignVersion, DocScope, WorkItemLink } from "../../api/client";
import { plain } from "../../api/wording";
import { PersonAvatar, personTone } from "../../components/PersonAvatar";
import { StateMark, stateAppearance } from "../../components/StateMark";
import { pill, quiet } from "../../components/ui";
import { libraryChanged } from "../../store/libraryReader";
import type { DesignRecord, DesignStage, VersionLine } from "./libraryStages";
import { isAsBuilt, signOffs, taskProgress } from "./libraryStages";
import { useWho } from "./people";

export type PlanArchiveClient = Partial<Pick<DaemonClient, "archivePlan" | "unarchivePlan" | "archiveDoc" | "unarchiveDoc" | "shipPlan">>;

/* What a row's Archive (or Unarchive) button does, if it has one: a Library doc's archive is the
   server's (the daemon falls back to this device's); a local draft's, or a doc's without a server
   archive, is this device's, and takes a local plan. */
export function archiveCall(doc: AnalysisDoc, client?: PlanArchiveClient): (() => Promise<unknown>) | null {
  const onServer = !doc.draft && doc.archived_at !== undefined;
  const id = onServer ? doc.id : doc.local_plan_id;
  const action = onServer
    ? (doc.archived ? client?.unarchiveDoc : client?.archiveDoc)
    : (doc.archived ? client?.unarchivePlan : client?.archivePlan);
  return id && action ? () => action.call(client, id) : null;
}

/* Mark shipped, or Undo shipped, for this Mac's own never-shared plan: approved or building, or marked
   shipped. A shared plan's is the Library's to allow (PlanOwnership). */
export function shipCall(doc: AnalysisDoc, client?: PlanArchiveClient): { to: "approved" | "shipped"; run: () => Promise<unknown> } | null {
  const id = doc.local_plan_id;
  const phase = doc.draft ? (doc.draft.shared ? undefined : doc.draft.phase) : doc.plan_phase;
  if (!id || doc.archived || !client?.shipPlan) return null;
  if (phase === "shipped") return { to: "approved", run: () => client.shipPlan!(id, "approved") };
  if (phase !== "approved" && phase !== "building") return null;
  // A draft row's version is this Mac's own; a saved copy's is the Library's count, which isn't the plan's.
  return { to: "shipped", run: () => client.shipPlan!(id, "shipped", doc.draft ? doc.latest_version : undefined) };
}

export function PlanArchiveAction({ doc, client }: { doc: AnalysisDoc; client?: PlanArchiveClient }) {
  const call = archiveCall(doc, client);
  return call && <CardAction label={doc.archived ? "Unarchive" : "Archive"} call={call} failed="Could not update the archive status." />;
}

export function PlanShipAction({ doc, client }: { doc: AnalysisDoc; client?: PlanArchiveClient }) {
  const ship = shipCall(doc, client);
  return ship && <CardAction name={`ship-${ship.to}`} label={ship.to === "shipped" ? "Mark shipped" : "Undo shipped"} call={ship.run}
    failed={ship.to === "shipped" ? "Could not mark the plan shipped." : "Could not undo shipped."} />;
}

/* A quiet button on a row or card that changes the plan, then has the Library read again. */
function CardAction({ name, label, call, failed }: { name?: string; label: string; call: () => Promise<unknown>; failed: string }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function change() {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      await call();
      libraryChanged();
    } catch (e) {
      setError(e instanceof Error ? plain(e.message) : failed);
    } finally {
      setBusy(false);
    }
  }

  return <>
    <button type="button" data-action={name} className={`${quiet} relative z-1 !px-2 !py-0.5 text-xs`} disabled={busy} onClick={() => void change()}>
      {label}
    </button>
    {error && <span role="alert" className="text-xs text-fail">{error}</span>}
  </>;
}

/* A design's scope, as the list's "Shared with" column names it. */
export function scopeLabel(scope?: DocScope, named?: DocScope[]): string {
  if (!scope || scope.kind === "user") return "Only me";
  const known = named?.find((s) => s.kind === scope.kind && s.id === scope.id);
  return known?.name || scope.name || (scope.kind === "org" ? "Organization" : `Team ${scope.id.slice(0, 8)}`);
}

/* What the pill says: the person's part when the design waits on them, else its stage (Building
   with how many of its plan's tasks merged). */
export function StagePill({ stage, need, record }: { stage: DesignStage; need: "review" | "changes" | null; record?: DesignRecord | null }) {
  if (need) return <span className={`${pill} whitespace-nowrap text-sap`} data-stage="needs-you">{need === "review" ? "Needs your approval" : "Changes requested"}</span>;
  const progress = taskProgress(record);
  const { wordClass } = stateAppearance(stage);
  const label = { building: "Building", approved: isAsBuilt(record) ? "As built" : "Ready to build", shipped: "Shipped", "in-review": "In review", drafting: "Drafting" }[stage];
  const shape = stage === "drafting" || stage === "in-review" ? "pill-hollow" : stage === "shipped" ? "" : "whitespace-nowrap";
  const tone = stage === "drafting" ? "text-ink-3" : wordClass;
  return <span className={`${pill} ${shape} ${tone}`} data-stage={stage} data-as-built={(stage === "approved" && isAsBuilt(record)) || undefined}>
    {label}{stage === "building" && progress ? ` · ${progress.merged} of ${progress.total} green` : ""}
  </span>;
}

/* Which version of its plan the row is at: "Version N", or "Draft" before the first. When the list
   knows a newer version than the detail read has reached, it says so beside it. */
export function VersionTag({ line }: { line: VersionLine }) {
  return (
    <span data-field="version" className="inline-flex flex-wrap items-center gap-x-2 text-[11.5px] text-ink-3">
      <span className={`${pill} pill-hollow whitespace-nowrap text-ink-2`} data-state={line.latest === null ? "draft" : "latest"} data-version={line.latest ?? undefined}>
        {line.latest === null ? "Draft" : `Version ${line.latest}`}
      </span>
      {line.newerPending && <span role="status" data-state="newer-pending">A newer version exists and hasn't arrived yet</span>}
    </span>
  );
}

/* A plan's earlier versions under its row: each Archived, opened read-only. */
export function ArchivedVersions({ versions, onOpen }: { versions: DesignVersion[]; onOpen(version: number): void }) {
  if (!versions.length) return null;
  return (
    <ul aria-label="Archived versions" data-field="archived-versions" className="flex flex-col pb-1 pl-8 pr-8">
      {versions.map((v) => (
        <li key={v.version} data-archived-version={v.version} data-state="archived" className="flex items-center gap-2 text-xs text-ink-3">
          <button type="button" className="py-0.5 text-left text-ink-2 hover:underline" onClick={() => onOpen(v.version)}>Version {v.version}</button>
          <span className={`${pill} pill-hollow text-ink-3`}>Archived</span>
        </li>
      ))}
    </ul>
  );
}

/* The linked work item's key and state; nothing until the design has one. */
export function WorkItem({ item }: { item?: WorkItemLink | null }) {
  if (!item?.key) return null;
  const { mark } = stateAppearance(item.tone === "active" ? "working" : item.tone ?? "");
  return (
    <span className="inline-flex items-center gap-[5px] whitespace-nowrap rounded-[3px] border border-line px-1.5 font-mono text-[11px] leading-[17px] text-ink-2" title={item.title ?? undefined} data-work-item={item.key}>
      <StateMark mark={mark === "none" ? "neutral" : mark} shape="dot" className="size-1.5!" />
      {item.state ? `${item.key} · ${item.state}` : item.key}
    </span>
  );
}

/* `sub` is their account id, which picks the colour and photo; `name`, where the caller's record has it. */
export function Face({ sub, name, ring }: { sub: string; name?: string; ring?: "done" }) {
  const who = useWho();
  const shown = name ?? who(sub);
  const shadow = ring === "done" ? "0 0 0 1.5px var(--canvas), 0 0 0 3px var(--pass)" : "0 0 0 1.5px var(--canvas)";
  return <PersonAvatar name={shown} sub={sub.includes("@") ? undefined : sub} appearance={{
    className: "inline-grid h-4 w-4 shrink-0 place-items-center rounded-full font-mono text-[7.5px] font-semibold leading-none text-canvas",
    style: { background: `var(${personTone(sub)})`, boxShadow: shadow },
  }} />;
}

/* The reviewers' faces (a ring once they signed the revision on screen) and how many required
   sign-offs are in; "—" for a design nobody reviews. */
export function SignOffs({ record, say }: { record?: DesignRecord | null; say?: string }) {
  const s = signOffs(record?.design);
  if (!s) return <span className="text-xs text-ink-3">—</span>;
  return (
    <span className="inline-flex items-center gap-2 text-xs text-ink-3" data-signed={`${s.signed}/${s.required}`}>
      <span className="inline-flex [&>*+*]:-ml-[5px]">{s.people.map((p) => <Face key={p.sub} sub={p.sub} ring={p.signed ? "done" : undefined} />)}</span>
      {say ? <span>{say}</span> : <span className="font-mono text-ink-2">{s.signed}/{s.required}</span>}
    </span>
  );
}
