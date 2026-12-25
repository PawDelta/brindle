/* The pieces a list row and a board card share: the stage pill, the linked work item, the
   reviewers' faces with their sign-off rings, and how the scope a design lives in is named. */

import { useState } from "react";
import type { AnalysisDoc, DaemonClient, DesignVersion, DocScope, WorkItemLink } from "../../api/client";
import { plain } from "../../api/wording";
import { pill, quiet } from "../../components/ui";
import { libraryChanged } from "../../store/libraryReader";
import type { DesignRecord, DesignStage, VersionLine } from "./libraryStages";
import { signOffs, taskProgress } from "./libraryStages";
import { useWho } from "./people";

export type PlanArchiveClient = Partial<Pick<DaemonClient, "archivePlan" | "unarchivePlan">>;

export function PlanArchiveAction({ doc, client }: { doc: AnalysisDoc; client?: PlanArchiveClient }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const id = doc.local_plan_id;
  const action = doc.archived ? client?.unarchivePlan : client?.archivePlan;
  if (!id || !action) return null;

  async function change() {
    if (busy || !id || !action) return;
    setBusy(true);
    setError(null);
    try {
      await action.call(client, id);
      libraryChanged();
    } catch (e) {
      setError(e instanceof Error ? plain(e.message) : "Could not update this plan's archive status.");
    } finally {
      setBusy(false);
    }
  }

  return <>
    <button type="button" className={`${quiet} relative z-1 !px-2 !py-0.5 text-xs`} disabled={busy} onClick={() => void change()}>
      {doc.archived ? "Unarchive" : "Archive"}
    </button>
    {error && <span role="alert" className="text-xs text-sap">{error}</span>}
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
  switch (stage) {
    case "building":
      return <span className={`${pill} whitespace-nowrap text-pass`} data-stage={stage}>Building{progress ? ` · ${progress.merged} of ${progress.total} green` : ""}</span>;
    case "approved":
      return <span className={`${pill} whitespace-nowrap text-pass`} data-stage={stage}>Ready to build</span>;
    case "shipped":
      return <span className={`${pill} text-ink-2`} data-stage={stage}>Shipped</span>;
    case "in-review":
      return <span className={`${pill} pill-hollow text-ink-2`} data-stage={stage}>In review</span>;
    default:
      return <span className={`${pill} pill-hollow text-ink-3`} data-stage={stage}>Drafting</span>;
  }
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
  const dot = item.tone === "done" ? "bg-pass" : item.tone === "active" ? "bg-[var(--group-1)]" : "bg-ink-3";
  return (
    <span className="inline-flex items-center gap-[5px] whitespace-nowrap rounded-[3px] border border-line px-1.5 font-mono text-[11px] leading-[17px] text-ink-2" title={item.title ?? undefined} data-work-item={item.key}>
      <i className={`h-1.5 w-1.5 shrink-0 rounded-full ${dot}`} />
      {item.state ? `${item.key} · ${item.state}` : item.key}
    </span>
  );
}

const TONES = ["--group-1", "--group-2", "--group-4", "--group-7", "--group-8", "--group-6", "--group-5", "--group-9"];
const tone = (sub: string) => TONES[[...sub].reduce((n, c) => (n * 31 + c.charCodeAt(0)) >>> 0, 7) % TONES.length];
/* Two letters for a person: the first of each part of their name or address. */
export function initials(who: string): string {
  const name = who.split("@")[0];
  const parts = name.split(/[._\-\s]+/).filter(Boolean);
  return (parts.length > 1 ? parts[0][0] + parts[1][0] : name.slice(0, 2)).toUpperCase();
}

/* `sub` is their account id, which picks the colour; `name`, where the caller's record has it. */
export function Face({ sub, ring, name }: { sub: string; ring?: "done" | "wait"; name?: string }) {
  const who = useWho();
  const shown = name ?? who(sub);
  const shadow = ring === "done" ? "0 0 0 1.5px var(--canvas), 0 0 0 3px var(--pass)" : ring === "wait" ? "0 0 0 1.5px var(--canvas), 0 0 0 3px var(--sap)" : "0 0 0 1.5px var(--canvas)";
  return (
    <span className="inline-grid h-4 w-4 shrink-0 place-items-center rounded-full font-mono text-[7.5px] font-semibold leading-none text-canvas" style={{ background: `var(${tone(sub)})`, boxShadow: shadow }} title={shown}>
      {initials(shown)}
    </span>
  );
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
