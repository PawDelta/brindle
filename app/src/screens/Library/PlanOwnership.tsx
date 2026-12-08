/* Who owns an approved shared plan and what this viewer may do about it, on a Library board card and
   in the plan reader (docs/design/plan-ownership-spec.md section 4; the approved mock is
   docs/design/plan-ownership-mock.html). The server's ownership block decides everything: the owner
   (or Unassigned), the build and the actions its `can` allows. Take it keeps the plan in Approved
   under the taker; Build claims it, and the column follows the server's build state. A refusal is
   said in place, on the card. Shown only by a daemon whose API has the ownership routes. */

import { useEffect, useRef, useState } from "react";
import type { DaemonClient } from "../../api/client";
import { DaemonError } from "../../api/errors";
import { speaksOwnership } from "../../api/engine";
import type { PlanOwnershipDTO, PlanOwnershipReplyDTO, SharePersonDTO } from "../../api/schema";
import { button, field, main, quiet } from "../../components/ui";
import { libraryChanged, useLibraryChanges } from "../../store/libraryReader";
import { Face } from "./parts";

export type OwnershipClient = Pick<DaemonClient, "takePlan" | "assignPlan" | "buildFromBoard" | "releasePlan" | "adminReleasePlan" | "designPeople">;
type ViewerClient = Pick<DaemonClient, "meta" | "account">;
const METHODS = ["meta", "account", "takePlan", "assignPlan", "buildFromBoard", "releasePlan", "adminReleasePlan", "designPeople"] as const;

/* The board's means to act on ownership: the client, who is looking (their account and org) and a
   fresh read of who is signed in now, to drop a reply that arrives for someone else. */
export interface Ownership {
  client: OwnershipClient;
  viewer: { id: string | null; org: string | null };
  repo?: string;
  whoNow(): Promise<string>;
}

const viewerKey = (v: { id?: string | null; org?: string | null }) => JSON.stringify([v.id ?? null, v.org ?? null]);

/* The ownership means for this client, or null: an older daemon (below the API with the routes), a
   client without the calls, or while the daemon has not said yet. */
export function useOwnership(client: Partial<OwnershipClient & ViewerClient>, repo?: string): Ownership | null {
  const [got, setGot] = useState<Ownership | null>(null);
  const capable = METHODS.every((m) => typeof client[m] === "function");
  useEffect(() => {
    setGot(null);
    if (!capable) return;
    const full = client as OwnershipClient & ViewerClient;
    let live = true;
    Promise.all([full.meta(), full.account(repo)]).then(([meta, account]) => {
      if (!live || !speaksOwnership(meta?.api_version)) return;
      setGot({
        client: full,
        viewer: { id: account?.subject ?? null, org: account?.org_id ?? null },
        repo,
        whoNow: () => full.account(repo).then((a) => viewerKey({ id: a?.subject, org: a?.org_id })),
      });
    }).catch(() => {});
    return () => { live = false; };
  }, [client, repo, capable]);
  return got;
}

/* What a change of ownership looks like: who owns it, how they got it, the claim, the last release
   and the migration lock. A reply computed against another of these is stale. Progress counts and
   `can` are not ownership. */
export function ownershipKey(o?: PlanOwnershipDTO | null): string {
  if (!o) return "none";
  return JSON.stringify([o.owner?.id ?? null, o.owner?.since ?? null, o.assigned?.at ?? null, o.build?.by.id ?? null, o.build?.at ?? null, o.last_release?.at ?? null, !!o.awaiting_owner_sync]);
}

/* The card's state, as the plan's table names them. */
export type OwnershipState = "awaiting-owner" | "unassigned" | "owned" | "claimed" | "building" | "shipped";
export function ownershipState(o: PlanOwnershipDTO): OwnershipState {
  if (o.build?.state === "shipped") return "shipped";
  if (o.build) return o.build.state === "claimed" && !o.build.merged && !o.build.total ? "claimed" : "building";
  if (o.awaiting_owner_sync) return "awaiting-owner";
  return o.owner ? "owned" : "unassigned";
}

export const isMine = (o: PlanOwnershipDTO | null | undefined, viewer: Ownership["viewer"] | undefined) =>
  !!o?.owner && !!viewer?.id && o.owner.id === viewer.id && o.build?.state !== "shipped";

const nameOf = (p: { id: string; name?: string | null } | null | undefined, viewer?: Ownership["viewer"]) =>
  !p ? "nobody" : viewer?.id && p.id === viewer.id ? "you" : p.name || "A teammate";

const day = (at?: number | null) => (at ? new Date(at * 1000).toLocaleDateString(undefined, { month: "short", day: "numeric" }) : null);

/* "Owner: you · assigned by Sam", or Unassigned. */
export function OwnerLine({ ownership, viewer }: { ownership: PlanOwnershipDTO; viewer: Ownership["viewer"] }) {
  const owner = ownership.owner;
  const state = ownershipState(ownership);
  if (!owner) {
    return (
      <span data-field="owner" data-state={state} className="flex items-center gap-1.5 text-xs text-ink-3">
        <span className="inline-grid h-4 w-4 place-items-center rounded-full bg-line text-[10px]" aria-hidden>–</span>
        <span>Unassigned</span>
      </span>
    );
  }
  const since = day(owner.since);
  return (
    <span data-field="owner" data-state={state} data-owner={owner.id} data-mine={isMine(ownership, viewer) || undefined} data-member={owner.member === false ? "false" : undefined}
      className="flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-xs text-ink-2">
      <Face sub={owner.name || owner.id} />
      <span>Owner: <b className="font-semibold text-ink">{nameOf(owner, viewer)}</b></span>
      {owner.member === false && <span className="text-sap">(no longer in the organization)</span>}
      {ownership.assigned && <span>· assigned by {nameOf(ownership.assigned.by, viewer)}</span>}
      {since && <span className="text-ink-3">· since {since}</span>}
    </span>
  );
}

type Action = "take" | "assign" | "build" | "release" | "admin_release";
type Refusal = { action: Action; code: string; holder: string | null };

/* What a refusal says, by its code: who has the plan where the server named them, the checkout a
   Build needs, the running workers; every other code shares one line. */
function refusalText(r: Refusal): string {
  const who = r.holder || "A teammate";
  switch (r.code) {
    case "taken": return `${who} took this a moment ago. Nothing changed for you.`;
    case "claimed": return `${who} is building this. Nothing changed for you.`;
    case "awaiting_owner_sync": return `Waiting for ${who}'s app to update before this plan can change hands.`;
    case "not_cloned": return "Clone this plan's repository on this machine, then press Build again.";
    case "task_running": return "Refused while a task is running. Stop the workers first.";
    default: return "That didn't go through: the plan has changed or this isn't allowed now.";
  }
}

/* The actions the server allows this viewer, each as the mock places them, and the line that says
   why a plan offers nothing. One request at a time; a reply is dropped if the plan's ownership, or
   who is signed in, changed while it was out. */
export function OwnershipActions({ docId, ownership, rev, means, onApplied }: {
  docId: string;
  ownership: PlanOwnershipDTO;
  /* The judged revision Build claims. */
  rev?: number | null;
  means: Ownership;
  onApplied(ownership: PlanOwnershipDTO): void;
}) {
  const { client, viewer, repo } = means;
  const [busy, setBusy] = useState<Action | null>(null);
  const [refused, setRefused] = useState<Refusal | null>(null);
  const [form, setForm] = useState<"assign" | "admin" | null>(null);
  const [people, setPeople] = useState<SharePersonDTO[] | null>(null);
  const [to, setTo] = useState("");
  const [reason, setReason] = useState("");
  const latest = useRef(ownership);
  latest.current = ownership;
  const applyLatest = useRef(onApplied);
  applyLatest.current = onApplied;
  const out = useRef(false);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);

  const can = ownership.can ?? {};
  const state = ownershipState(ownership);
  const mine = isMine(ownership, viewer);
  const buildRev = ownership.build?.rev ?? rev ?? null;

  const run = async (action: Action, call: () => Promise<PlanOwnershipReplyDTO>) => {
    if (out.current) return;
    out.current = true;
    const base = ownershipKey(latest.current);
    const who = viewerKey(viewer);
    setBusy(action);
    setRefused(null);
    let reply: PlanOwnershipReplyDTO | null = null;
    let error: unknown = null;
    try { reply = await call(); } catch (e) { error = e; }
    // Who is signed in now: an unreadable answer counts as someone else.
    const still = await means.whoNow().then((now) => now === who, () => false);
    out.current = false;
    if (!mounted.current) return;
    setBusy(null);
    const stale = !still || ownershipKey(latest.current) !== base;
    if (stale) {
      libraryChanged();
      return;
    }
    if (reply) {
      setForm(null);
      applyLatest.current(reply.ownership);
      libraryChanged();
      return;
    }
    const code = error instanceof DaemonError ? error.code : "failed";
    setRefused({ action, code, holder: error instanceof DaemonError ? error.holder?.name ?? null : null });
    // Show the plan as it now is; a missing checkout changed nothing on the server.
    if (code !== "not_cloned") libraryChanged();
  };

  const take = () => void run("take", () => client.takePlan(docId));
  const build = () => { if (buildRev != null) void run("build", () => client.buildFromBoard(docId, buildRev)); };
  const release = (stopWorkers = false) => void run("release", () => client.releasePlan(docId, stopWorkers ? { stopWorkers } : {}));
  const assign = () => { if (to) void run("assign", () => client.assignPlan(docId, to)); };
  const adminRelease = () => { if (reason.trim()) void run("admin_release", () => client.adminReleasePlan(docId, reason.trim())); };
  const openAssign = () => {
    setForm("assign");
    setTo("");
    if (people) return;
    client.designPeople(docId, {}, repo).then((got) => mounted.current && setPeople(got.people), () => mounted.current && setPeople([]));
  };

  const disabled = busy !== null;
  const btn = (action: Action, label: string, onClick: () => void, primary = false) => (
    <button type="button" data-action={action} data-busy={busy === action || undefined} disabled={disabled} className={primary ? main : button} onClick={onClick}>{label}</button>
  );
  const owner = ownership.owner;
  const release_ = ownership.last_release;
  const lines: { state: string; text: string }[] = [];
  if (state === "awaiting-owner") lines.push({ state: "awaiting-owner", text: "Waiting for the owner's app to update before it can change hands." });
  else if (state === "unassigned" && !can.take && !can.build && !can.assign) lines.push({ state: "no-actions", text: "Someone with edit access can take this, or assign it to you." });
  else if (state === "owned" && !mine) lines.push({ state: "owned-by-other", text: `${nameOf(owner, viewer)} owns this and has not started building.` });
  else if ((state === "claimed" || state === "building") && !mine) lines.push({ state: "built-by-other", text: `${nameOf(owner, viewer)} is building this.` });
  else if (state === "claimed" && mine) lines.push({ state: "claimed-not-started", text: "Build claimed, not started. Press Build again to pick it up." });
  if (release_ && !owner) {
    const done = release_.done?.length ?? 0;
    const branches = release_.branches?.length ?? 0;
    lines.push({ state: "released", text: `Released by ${nameOf(release_.by, viewer)}: ${done} merged${branches ? `, ${branches} unfinished branch${branches === 1 ? "" : "es"} named for the next owner` : ""}.` });
    if (release_.reason) lines.push({ state: "admin-reason", text: `An admin released it. Reason: ${release_.reason}` });
    if (release_.note) lines.push({ state: "release-note", text: `Their note: ${release_.note}` });
  }

  const others = (people ?? []).filter((p) => p.id !== owner?.id);
  return (
    <div className="flex flex-wrap items-center gap-1.5 text-xs text-ink-2" data-field="ownership-actions" data-state={state} data-busy={busy ?? undefined}>
      {refused && (
        <span role="status" data-state="refused" data-code={refused.code} className="basis-full text-sap">
          {refusalText(refused)}
          {refused.code === "task_running" && refused.action === "release" && can.release && (
            <button type="button" data-action="release-stop-workers" disabled={disabled} className={`${quiet} ml-1`} onClick={() => release(true)}>Stop workers and release</button>
          )}
        </span>
      )}
      {lines.map((l) => <span key={l.state} data-state={l.state} className="basis-full">{l.text}</span>)}
      {can.take && btn("take", "Take it", take, true)}
      {can.build && buildRev != null && btn("build", "Build", build, mine || !can.take)}
      {can.release && btn("release", "Release", () => release())}
      {can.assign && form !== "assign" && btn("assign", "Assign…", openAssign)}
      {can.admin_release && form !== "admin" && btn("admin_release", "Release as admin…", () => { setForm("admin"); setReason(""); })}
      {can.assign && form === "assign" && (
        <span className="flex basis-full flex-wrap items-center gap-1.5" data-field="assign-picker">
          <select aria-label="Teammate to assign this to" className={field} value={to} disabled={disabled || people === null} onChange={(e) => setTo(e.target.value)}>
            <option value="">{people === null ? "Loading teammates…" : "Assign to…"}</option>
            {others.map((p) => <option key={p.id} value={p.id}>{viewer.id && p.id === viewer.id ? "Me" : p.display_name || p.email}</option>)}
          </select>
          <button type="button" data-action="assign-confirm" data-busy={busy === "assign" || undefined} disabled={disabled || !to} className={button} onClick={assign}>Assign</button>
          <button type="button" className={quiet} disabled={disabled} onClick={() => setForm(null)}>Cancel</button>
        </span>
      )}
      {can.admin_release && form === "admin" && (
        <span className="flex basis-full flex-wrap items-center gap-1.5" data-field="admin-release-form">
          <input type="text" aria-label="Reason for the admin release" placeholder="Reason (required, audited)" className={`${field} min-w-0 flex-1`} value={reason} disabled={disabled} onChange={(e) => setReason(e.target.value)} />
          <button type="button" data-action="admin-release-confirm" data-busy={busy === "admin_release" || undefined} disabled={disabled || !reason.trim()} className={main} onClick={adminRelease}>Release</button>
          <button type="button" className={quiet} disabled={disabled} onClick={() => setForm(null)}>Cancel</button>
        </span>
      )}
    </div>
  );
}

/* The plan reader's strip: "written by" and, when someone else has it, "owned by" (or "built by
   you" for a plan imported here), the banner on the author's copy once it changed hands, and the
   same actions as the board's card. Reads the design's detail for the block; nothing on a daemon
   without the routes or a plan with no ownership block. */
export function ReaderOwnership({ client, docId, repo }: { client: Partial<OwnershipClient & ViewerClient> & Pick<DaemonClient, "doc">; docId: string; repo?: string }) {
  const means = useOwnership(client, repo);
  const [read, setRead] = useState<{ docId: string; ownership: PlanOwnershipDTO | null; rev: number | null } | null>(null);
  const [applied, setApplied] = useState<Applied>(() => new Map());
  // An action here asks the Library again (libraryChanged): this strip reads the plan again with it.
  const changes = useLibraryChanges();
  useEffect(() => {
    if (!means) return;
    let live = true;
    client.doc(docId, repo).then((d) => live && setRead({ docId, ownership: d.design?.ownership ?? null, rev: d.design?.rev ?? null }), () => {});
    return () => { live = false; };
  }, [client, docId, repo, means, changes]);
  const recorded = read?.docId === docId ? read.ownership : null;
  const ownership = effectiveOwnership(applied, docId, recorded);
  if (!means || !ownership) return null;
  const { viewer } = means;
  const author = ownership.author;
  const owner = ownership.owner;
  const builder = ownership.build?.by;
  const builtHere = !!builder && builder.id === viewer.id && author.id !== viewer.id;
  const authorsCopy = author.id === viewer.id && !!owner && owner.id !== viewer.id;
  return (
    <div data-testid="plan-ownership" data-state={ownershipState(ownership)} className="flex flex-col gap-1.5 border-b border-line px-s3 py-2 text-xs text-ink-2">
      <span data-field="byline" className="flex flex-wrap items-center gap-x-1.5">
        <span>written by {nameOf(author, viewer)}</span>
        {builtHere ? <span data-state="built-by-you">· built by you</span>
          : owner && owner.id !== author.id && <span data-state="owned-by">· owned by {nameOf(owner, viewer)}</span>}
      </span>
      {authorsCopy && (
        <span role="note" data-state="taken" className="text-ink-2">
          {`Owned by ${owner.name || "a teammate"} now. Your copy stays readable, with its history; it can no longer be revised or built here.`}
        </span>
      )}
      <OwnerLine ownership={ownership} viewer={viewer} />
      {ownershipState(ownership) !== "shipped" && (
        <OwnershipActions key={docId} docId={docId} ownership={ownership} rev={read?.rev} means={means}
          onApplied={(next) => setApplied(new Map([[docId, { base: ownershipKey(recorded), ownership: next }]]))} />
      )}
    </div>
  );
}

/* A reply applied over the record it was computed against: shown until the record itself changes
   (a fresh read of the Library), then the record speaks again. */
export type Applied = Map<string, { base: string; ownership: PlanOwnershipDTO }>;
export function effectiveOwnership(applied: Applied, docId: string, recorded?: PlanOwnershipDTO | null): PlanOwnershipDTO | null | undefined {
  const over = applied.get(docId);
  return over && over.base === ownershipKey(recorded) ? over.ownership : recorded;
}
